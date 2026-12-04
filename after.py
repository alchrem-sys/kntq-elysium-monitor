"""KNTQ spread Elysium (KyberSwap) <-> Aftermath (KNTQ-USDC perp, Sui), in its own pinned message.

Everything is priced for one chunk (default $500, the size the owner and his friends fill in):
    in   buy the chunk on Elysium, short that KNTQ into Aftermath's bids (taker fee)
         in%  = dollars from the short / dollars spent - 1
    out  sell that KNTQ on Elysium, close the short into Aftermath's asks (taker fee)
         out% = dollars from the Elysium sale / dollars to close - 1
    bridge-out: the same, but the KNTQ is sold on Hyperliquid spot (after the ~24 h bridge)

/in 8 25000 [avg buy]  the position: entered at an 8% spread with 25k KNTQ. The pin then shows
    PnL EL     = gap at entry - cost of the out leg on Elysium now
    PnL Bridge = gap at entry - cost of the out leg via Hyperliquid now
    gap at entry = qty * avg buy * 8% (avg buy: given, or today's Elysium price) minus the opening
    taker fee; out legs priced per chunk. Funding is not included.

Aftermath's market maker sometimes pulls its quotes 1.5%+ away from the price, leaving dust on
top. A side counts as normal when the chunk fills within 1% of the mid; when it does not, the
last normal side is used instead (its age is shown). The hedge calculator site uses the same book.

/push after 5    group message + Pushover when the spread holds 5% for 3 quotes in a row
                 (group again on every further +1%, Pushover at most once per 4 hours, re-armed 0.5% under)
/push after off  disable; /push after shows the state
/pinafter [500|off]  the pinned message (on by default), chunk size
"""
from __future__ import annotations

import asyncio
import logging
import re
import time

import httpx

from datetime import datetime
from zoneinfo import ZoneInfo

from base import sell_into
from config import KNTQ_ELYSIUM, USDC_ELYSIUM
from confirm import Confirm

log = logging.getLogger("after")

PUSH_AFTER_RE = re.compile(r"^/push(?:@\S+)?\s+after(?:\s+(off|[0-9]*\.?[0-9]+))?\s*%?\s*$", re.I)
PINAFTER_RE = re.compile(r"^/pinafter(?:@\S+)?(?:\s+(off|on|[0-9.,]+\s*k?))?\s*$", re.I)
IN_RE = re.compile(r"^/in(?:@\S+)?(?:\s+(off)|\s+(-?[0-9]+(?:[.,][0-9]+)?)\s*%?\s+([0-9][0-9.,]*\s*k?)"
                   r"(?:\s+([0-9]*[.,]?[0-9]+))?)?\s*$", re.I)

AFTER_MARKET = "0x4d64315dc9267071d794a7fb021d78f62893d4dd60c5e5b3cd87f76ee7a3a7a0"   # KNTQ-USDC perp
AFTER_BOOK = "https://aftermath.finance/api/perpetuals/markets/orderbooks"
AFTER_URL = "https://aftermath.finance/perpetuals/KNTQ-USDC"
KYBER_URL = "https://kyberswap.com/swap/elysium/usdc-to-kntq"
KYBER_SELL_URL = "https://kyberswap.com/swap/elysium/kntq-to-usdc"
CHUNK_USD = 500.0           # owner, 2026-12-04: they fill in $500 pieces
NORMAL_BAND_PCT = 1.0       # a side is "normal" when the chunk fills within 1% of the mid
EDIT_S = 15.0
FORCE_EDIT_S = 60.0
WARSAW = ZoneInfo("Europe/Warsaw")
AFTER_TAKER_PCT = 0.045     # marketParams.takerFee 0.00045
POLL_S = 10.0
STALE_S = 60.0
ESCALATION_PCT = 1.0
CLEAR_MARGIN_PCT = 0.5
PUSH_GAP_S = 4 * 3600.0   # owner, 2026-12-02: Pushover for this spread at most once every 4 hours
NAME = "Kyber Elysium → шорт After"


def _num(v: str) -> float:
    v = v.replace(" ", "").replace(",", ".")
    k = v.lower().endswith("k")
    return float(v[:-1] if k else v) * (1000 if k else 1)


def _now_local() -> str:
    return datetime.now(WARSAW).strftime("%H:%M:%S")


def depth_within(levels: list, limit: float, bid: bool) -> float:
    """KNTQ resting no worse than `limit` (bids at/above it, asks at/below it)."""
    return sum(float(lv["size"]) for lv in levels
               if (float(lv["price"]) >= limit if bid else float(lv["price"]) <= limit))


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
    def __init__(self, cfg, markets, http: httpx.AsyncClient, store, tg, push, core=None):
        self.cfg, self.markets, self.http = cfg, markets, http
        self.store, self.tg, self.push, self.core = store, tg, push, core
        self.snap: dict = {}
        self._conf = Confirm()
        self.on_quote = None
        self._good: dict = {}           # side -> (levels, ts) of the last normal side
        self._last_text, self._last_edit = "", 0.0

    @property
    def size(self) -> float:
        return float(self.rec.get("size") or CHUNK_USD)

    @property
    def rec(self) -> dict:
        return self.store.get("after")

    @property
    def pct(self) -> float | None:
        return self.rec.get("pct")

    async def book(self) -> dict | None:
        """Aftermath's book with the market maker's wide quotes filtered out (see module doc)."""
        ob = await self.raw_book()
        if not ob:
            return None
        bb, ba = float(ob["bids"][0]["price"]), float(ob["asks"][0]["price"])
        mid = (bb + ba) / 2
        need = self.size / mid
        now = time.time()
        out = {"mid": mid}
        for side, bid in (("bids", True), ("asks", False)):
            limit = mid * (1 - NORMAL_BAND_PCT / 100) if bid else mid * (1 + NORMAL_BAND_PCT / 100)
            if depth_within(ob[side], limit, bid) >= need:
                self._good[side] = (ob[side], now)
                out[side], out[side + "_age"] = ob[side], 0.0
            elif side in self._good:
                lv, ts = self._good[side]
                out[side], out[side + "_age"] = lv, now - ts
            else:
                out[side], out[side + "_age"], out[side + "_wide"] = ob[side], 0.0, True
        return out

    async def raw_book(self) -> dict | None:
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
        size = self.size
        ob, q = await asyncio.gather(
            self.book(), self.markets.quote_elysium(USDC_ELYSIUM, KNTQ_ELYSIUM, str(int(size * 1e6)), soft=True))
        if not ob or not q or q[0] <= 0:
            return None
        qty = q[0] / 1e18
        fee = AFTER_TAKER_PCT / 100.0
        s: dict = {"ts": time.time(), "size": size, "qty": qty, "buy": size / qty,
                   "af_bid": float(ob["bids"][0]["price"]), "af_ask": float(ob["asks"][0]["price"]),
                   "bids_age": ob.get("bids_age", 0.0), "asks_age": ob.get("asks_age", 0.0),
                   "wide": bool(ob.get("bids_wide") or ob.get("asks_wide"))}
        sold = walk_qty(ob["bids"], qty)
        if sold:
            out = sold[0] * (1 - fee)
            s.update(pct=(out / size - 1) * 100, sell=out / qty, worst=sold[1], usd=out - size)
            self._conf.add(s["pct"])
        else:
            s["thin"] = True
            self._conf.reset()
        el, hl = await asyncio.gather(
            self.markets.quote_elysium(KNTQ_ELYSIUM, USDC_ELYSIUM, str(int(qty * 1e18)), soft=True),
            self.core.sides() if self.core is not None else asyncio.sleep(0))
        back = walk_qty(ob["asks"], qty)
        if back:
            s["close"] = back[0] * (1 + fee) / qty             # per KNTQ, with the fee
            s["af_close"] = back[0] / qty
            if el and el[0] > 0:
                s["el_px"] = el[0] / 1e6 / qty
                s["out_pct"] = (s["el_px"] / s["close"] - 1) * 100
            if hl:
                h = sell_into(hl[0], qty)
                if h:
                    s["hl_px"] = h[0] * (1 - self.cfg.taker_fee_pct / 100.0) / qty
                    s["br_pct"] = (s["hl_px"] / s["close"] - 1) * 100
        else:
            s["out_thin"] = True
        self.snap = s
        await self._alert(s)
        if self.on_quote:
            self.on_quote()
        return s

    def pnl(self, s: dict | None = None) -> dict | None:
        """PnL of the /in position if it were closed now, chunk by chunk, on each route."""
        s, r = s or self.snap, self.rec
        pct, qty = r.get("in_pct"), r.get("in_qty")
        if pct is None or not qty or not s or "close" not in s:
            return None
        b = float(r.get("in_px") or s["buy"])
        fee = AFTER_TAKER_PCT / 100.0
        gap = qty * b * pct / 100 - qty * b * (1 + pct / 100) * fee     # minus the opening taker fee
        out = {"gap": gap, "b": b}
        if "el_px" in s:
            out["el"] = gap - qty * (s["close"] - s["el_px"])
        if "hl_px" in s:
            out["br"] = gap - qty * (s["close"] - s["hl_px"])
        return out

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.round()
                if self.rec.get("pin_on", True):
                    await self._maybe_publish()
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

    @staticmethod
    def _f(v: float | None, d: int = 5) -> str:
        return "-" if v is None else f"{v:.{d}f}"

    def render(self) -> str:
        s = self.snap
        head = f"🔀 <b>KNTQ Elysium ⇄ Aftermath</b> · по ${self.size:,.0f}"
        if not s:
            return head + "\n⏳ чекаю перше котирування\n🕐 " + _now_local()
        w = 21
        inp = "затонко" if s.get("thin") else f"{s['pct']:+.2f}%"
        outp = "затонко" if s.get("out_thin") else (f"{s['out_pct']:+.2f}%" if "out_pct" in s else "-")
        rows = [("IN  " + inp, "OUT " + outp),
                ("After шорт " + self._f(s.get("sell")), "After закр " + self._f(s.get("close"))),
                ("Elysium    " + self._f(s.get("buy")), "Elysium    " + self._f(s.get("el_px")))]
        table = "\n".join(a.ljust(w) + b for a, b in rows)
        lines = [head, f"<pre>{table}</pre>"]
        p = self.pnl()
        r = self.rec
        if p:
            usd = lambda v: ("+" if v >= 0 else "−") + f"${abs(v):,.2f}"   # noqa: E731
            el = usd(p["el"]) if "el" in p else "-"
            br = usd(p["br"]) if "br" in p else "-"
            lines.append(f"PnL EL - <b>{el}</b>")
            lines.append(f"PnL Bridge - <b>{br}</b>" + (f" (HL {s['hl_px']:.5f})" if "hl_px" in s else ""))
            lines.append(f"позиція {r['in_qty']:,.0f} KNTQ, вхід {r['in_pct']:g}%"
                         + (f" по {r['in_px']:.5f}" if r.get("in_px") else "") + " · без фандингу")
        else:
            lines.append("PnL: напиши <code>/in 8 25000</code> (спред входу %, кількість KNTQ)")
        ages = [f"{n} {a / 60:.0f} хв тому" for n, a in (("біди", s.get("bids_age", 0)), ("аски", s.get("asks_age", 0)))
                if a > 0]
        if ages:
            lines.append("⚠️ ММ на Aftermath розсунув лімітки: беру останній нормальний стакан (" + ", ".join(ages) + ")")
        elif s.get("wide"):
            lines.append("⚠️ ММ на Aftermath розсунув лімітки, нормального стакану ще не бачив")
        age = time.time() - s["ts"]
        if age > STALE_S:
            lines.append(f"⚠️ котирування {age:.0f} с тому")
        thr = self.pct
        lines.append(f"🕐 {_now_local()} · " + (f"алерт від {thr:g}%" if thr else "алерт вимкнено"))
        return "\n".join(lines)

    @staticmethod
    def _buttons() -> dict:
        return {"inline_keyboard": [[{"text": "Kyber купити", "url": KYBER_URL},
                                     {"text": "Kyber продати", "url": KYBER_SELL_URL}],
                                    [{"text": "Aftermath KNTQ", "url": AFTER_URL}]]}

    async def _maybe_publish(self, force: bool = False) -> None:
        text = self.render()
        now = time.monotonic()
        if not force and (now - self._last_edit < EDIT_S or
                          (text.split("🕐")[0] == self._last_text.split("🕐")[0] and now - self._last_edit < FORCE_EDIT_S)):
            return
        await self._publish(text)
        self._last_text, self._last_edit = text, now

    async def _publish(self, text: str) -> None:
        mid = self.rec.get("message_id")
        if mid:
            r = await self.tg.call("editMessageText", message_id=mid, text=text, parse_mode="HTML",
                                   disable_web_page_preview=True, reply_markup=self._buttons())
            desc = r.get("description") or ""
            if r.get("ok") or "not modified" in desc:
                return
            if "not found" not in desc and "can't be edited" not in desc:
                log.warning("after pin edit failed (%s); will retry", desc)
                return
        r = await self.tg.call("sendMessage", text=text, parse_mode="HTML", disable_web_page_preview=True,
                               disable_notification=True, reply_markup=self._buttons())
        if not r.get("ok"):
            log.warning("after pin send failed: %s", r.get("description"))
            return
        mid = r["result"]["message_id"]
        p = await self.tg.call("pinChatMessage", message_id=mid, disable_notification=True)
        if not p.get("ok"):
            log.warning("after pin failed (bot needs 'Pin messages' right): %s", p.get("description"))
        self.store.update("after", message_id=mid)
        await self.store.save_settings()
        log.info("pinned Elysium <-> Aftermath message %s", mid)

    async def pin_command(self, arg: str | None) -> bool:
        arg = (arg or "").strip().lower()
        if arg == "off":
            mid = self.rec.get("message_id")
            if mid:
                await self.tg.call("unpinChatMessage", message_id=mid)
            self.store.update("after", pin_on=False, message_id=None)
            await self.tg.send("🔀 Закріп Elysium ⇄ Aftermath вимкнено.")
            return True
        if arg and arg != "on":
            size = _num(arg)
            if not 20 <= size <= 100_000:
                await self.tg.send("Сума від $20 до $100k, напр. <code>/pinafter 500</code>")
                return False
            self.store.update("after", size=size)
            self._good.clear()
        old = self.rec.get("message_id")
        if old and not arg:
            await self.tg.call("unpinChatMessage", message_id=old)
            self.store.update("after", message_id=None)
        self.store.update("after", pin_on=True)
        try:
            await self.round()
        except Exception as exc:  # noqa: BLE001
            log.warning("after first quote failed: %s", exc)
        await self._maybe_publish(force=True)
        return True

    async def in_command(self, m) -> bool:
        if m.group(1):
            self.store.update("after", in_pct=None, in_qty=None, in_px=None)
            await self.tg.send("🔀 Позицію для PnL прибрано.")
            await self._maybe_publish(force=True)
            return True
        if m.group(2) is None:
            r = self.rec
            await self.tg.send((f"Позиція: {r['in_qty']:,.0f} KNTQ з {r['in_pct']:g}%"
                                + (f" по {r['in_px']:.5f}" if r.get("in_px") else "") if r.get("in_qty")
                                else "Позиції нема.")
                               + "\n<code>/in 8 25000</code> — зайшов з 8% на 25k KNTQ · "
                               "<code>/in 8 25000 0.199</code> — з середньою купівлі · <code>/in off</code>")
            return False
        pct, qty = _num(m.group(2)), _num(m.group(3).replace(",", ""))
        px = _num(m.group(4)) if m.group(4) else None
        if not (-50 <= pct <= 200 and 1 <= qty <= 100_000_000) or (px is not None and not 0 < px < 100):
            await self.tg.send("Напр. <code>/in 8 25000</code>: спред входу 8%, 25000 KNTQ.")
            return False
        self.store.update("after", in_pct=pct, in_qty=qty, in_px=px)
        p = self.pnl()
        await self.tg.send(f"🔀 Позиція: {qty:,.0f} KNTQ з {pct:g}%"
                           + (f" (купівля по {px:.5f})" if px else " (купівля ≈ поточна ціна Elysium)")
                           + (f"\nPnL EL {p['el']:+,.2f}$ · PnL Bridge {p['br']:+,.2f}$" if p and "el" in p and "br" in p else "")
                           + "\nPnL оновлюється в закріпі.")
        await self._maybe_publish(force=True)
        return True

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
