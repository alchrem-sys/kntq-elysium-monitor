"""KNTQ spread: buy on Elysium (KyberSwap, USDC -> KNTQ), short on Aftermath (KNTQ-USDC perp, Sui).

For the pin's dollar size: Kyber says how much KNTQ the USDC buys on Elysium, that quantity
is sold into Aftermath's bids with the taker fee.

    spread% = dollars from the Aftermath short / dollars spent on Elysium - 1

This is the hedge for moving KNTQ off Elysium (canonical bridge ~24 h): funding over the
hold, the bridge and the closing legs are not included.

/push after 5    group message + Pushover when the spread holds 5% for 3 quotes in a row
                 (group again on every further +1%, Pushover at most once per 4 hours, re-armed 0.5% under)
/push after off  disable; /push after shows the state
"""
from __future__ import annotations

import asyncio
import logging
import re
import time

import httpx

from config import KNTQ_ELYSIUM, USDC_ELYSIUM
from confirm import Confirm

log = logging.getLogger("after")

PUSH_AFTER_RE = re.compile(r"^/push(?:@\S+)?\s+after(?:\s+(off|[0-9]*\.?[0-9]+))?\s*%?\s*$", re.I)

AFTER_MARKET = "0x4d64315dc9267071d794a7fb021d78f62893d4dd60c5e5b3cd87f76ee7a3a7a0"   # KNTQ-USDC perp
AFTER_BOOK = "https://aftermath.finance/api/perpetuals/markets/orderbooks"
AFTER_URL = "https://aftermath.finance/perpetuals/KNTQ-USDC"
KYBER_URL = "https://kyberswap.com/swap/elysium/usdc-to-kntq"
AFTER_TAKER_PCT = 0.045     # marketParams.takerFee 0.00045
POLL_S = 10.0
STALE_S = 60.0
ESCALATION_PCT = 1.0
CLEAR_MARGIN_PCT = 0.5
PUSH_GAP_S = 4 * 3600.0   # owner, 2026-12-02: Pushover for this spread at most once every 4 hours
NAME = "Kyber Elysium → шорт After"


def walk_qty(levels: list, qty: float) -> tuple[float, float] | None:
    """Aftermath side [{price, size}], take `qty` KNTQ: (dollars, worst price). None if too thin."""
    left, got = qty, 0.0
    for lv in levels:
        px, sz = float(lv["price"]), float(lv["size"])
        take = min(left, sz)
        got += take * px
        left -= take
        if left <= 1e-9:
            return got, px
    return None


def walk_usd(levels: list, usd: float) -> tuple[float, float] | None:
    """Aftermath side, spend `usd`: (quantity, worst price). None if too thin."""
    left, qty = usd, 0.0
    for lv in levels:
        px, sz = float(lv["price"]), float(lv["size"])
        take = min(left / px, sz)
        qty += take
        left -= take * px
        if left <= 1e-6:
            return qty, px
    return None


class AfterScan:
    def __init__(self, cfg, markets, http: httpx.AsyncClient, store, tg, push, size_fn):
        self.cfg, self.markets, self.http = cfg, markets, http
        self.store, self.tg, self.push, self.size_fn = store, tg, push, size_fn
        self.snap: dict = {}
        self._conf = Confirm()
        self.on_quote = None

    @property
    def rec(self) -> dict:
        return self.store.get("after")

    @property
    def pct(self) -> float | None:
        return self.rec.get("pct")

    async def book(self) -> dict | None:
        try:
            r = await self.http.post(AFTER_BOOK, json={"marketIds": [AFTER_MARKET]}, timeout=10)
            if r.is_success:
                ob = (r.json().get("orderbooks") or [{}])[0].get("orderbook") or {}
                if ob.get("bids") and ob.get("asks"):
                    return ob
            log.warning("Aftermath book %s: %s", r.status_code, r.text[:120])
        except (httpx.HTTPError, ValueError, IndexError, AttributeError) as exc:
            log.warning("Aftermath book error: %s", exc)
        return None

    async def round(self) -> dict | None:
        size = float(self.size_fn())
        ob, q = await asyncio.gather(
            self.book(), self.markets.quote_elysium(USDC_ELYSIUM, KNTQ_ELYSIUM, str(int(size * 1e6)), soft=True))
        if not ob or not q or q[0] <= 0:
            return None
        qty = q[0] / 1e18
        s: dict = {"ts": time.time(), "size": size, "qty": qty, "buy": size / qty,
                   "af_bid": float(ob["bids"][0]["price"]), "af_ask": float(ob["asks"][0]["price"])}
        sold = walk_qty(ob["bids"], qty)
        if sold:
            out = sold[0] * (1 - AFTER_TAKER_PCT / 100.0)
            s.update(pct=(out / size - 1) * 100, sell=out / qty, worst=sold[1], usd=out - size)
            self._conf.add(s["pct"])
        else:
            s["thin"] = True
            self._conf.reset()
        self.snap = s
        await self._alert(s)
        if self.on_quote:
            self.on_quote()
        return s

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.round()
            except Exception as exc:  # noqa: BLE001 - a bad round must not kill the loop
                log.warning("after round failed: %s", exc)
            try:
                await asyncio.wait_for(stop.wait(), timeout=POLL_S)
            except asyncio.TimeoutError:
                pass

    async def _alert(self, s: dict) -> None:
        thr, held, at = self.pct, self._conf.low(), self.rec.get("at")
        if not thr or held is None or "pct" not in s:
            return
        if held >= thr and (at is None or held >= at + ESCALATION_PCT):
            now = time.time()
            loud = now - float(self.rec.get("pushed") or 0) >= PUSH_GAP_S
            self.store.update("after", at=round(held, 3), **({"pushed": now} if loud else {}))
            text = (f"🔀 <b>KNTQ {NAME} {s['pct']:+.2f}%</b>  (поріг {thr:g}%)\n"
                    f"${s['size']:,.0f}: купівля Elysium {s['buy']:.5f} → шорт After {s['sell']:.5f}, "
                    f"≈ ${s['usd']:+,.2f}\n"
                    f"After бід {s['af_bid']:.5f} / аск {s['af_ask']:.5f} · без фандингу і бриджа"
                    + ("" if loud else "\n🔇 без пуша: Pushover по цьому спреду не частіше раз на 4 год"))
            await self.tg.send(text, [[{"text": "Kyber KNTQ (Elysium)", "url": KYBER_URL},
                                       {"text": "Aftermath KNTQ", "url": AFTER_URL}]])
            if loud and self.push is not None:
                await self.push(f"KNTQ Elysium → шорт After {s['pct']:+.2f}%",
                                f"${s['size']:,.0f}: {s['buy']:.5f} → {s['sell']:.5f}, ≈ ${s['usd']:+,.2f}",
                                url=AFTER_URL, url_title="Aftermath KNTQ")
            log.info("after alert %+.2f%%", s["pct"])
        elif at is not None and held < thr - CLEAR_MARGIN_PCT:
            self.store.update("after", at=None)

    def lines(self) -> list[str]:
        s = self.snap
        if not s or time.time() - s["ts"] > STALE_S:
            return [f"{NAME}: ⏳ немає свіжого котирування"]
        if s.get("thin"):
            return [f"⚪️ {NAME}: біди Aftermath затонкі на ${s['size']:,.0f}"]
        thr = self.pct
        mark = "🟢" if (thr and s["pct"] >= thr) else ("🟡" if s["pct"] > 0 else "🔴")
        return [f"{mark} {NAME}: <b>{s['pct']:+.2f}%</b> · {s['buy']:.5f} → {s['sell']:.5f}"]

    async def command(self, arg: str | None) -> bool:
        if arg is None:
            thr = self.pct
            await self.tg.send("\n".join(self.lines()) + "\n\n"
                               f"Алерт: {f'від <b>{thr:g}%</b>' if thr else 'вимкнено'}\n"
                               "<code>/push after 5</code> — поріг · <code>/push after off</code> — вимкнути")
            return False
        if arg.lower() == "off":
            self.store.update("after", pct=None, at=None)
            await self.tg.send("🔕 Алерт KNTQ Elysium → шорт After вимкнено.")
            return True
        pct = float(arg)
        if not 0.1 <= pct <= 100:
            await self.tg.send("Поріг від 0.1% до 100%, напр. <code>/push after 5</code>")
            return False
        self.store.update("after", pct=pct, at=None)
        await self.tg.send(f"🔀 Алерт KNTQ: купівля на Elysium (Kyber) і шорт на Aftermath від <b>{pct:g}%</b>, "
                           f"3 котирування підряд: повідомлення сюди і Pushover (далі на кожні +{ESCALATION_PCT:g}%, "
                           "Pushover не частіше раз на 4 год).")
        return True
