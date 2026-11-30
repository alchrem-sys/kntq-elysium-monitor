"""KNTQ spread from a HyperEVM DEX to Elysium: buy KNTQ for USDC on HyperEVM
through KyberSwap, bridge it to Elysium, sell it there.

Same lap as the HyperCore one, only the buy leg changes: no HL taker fee, the
DEX price impact instead. After the investor unlock (2026-11-27) the new
holders may sell into the HyperEVM pools, which would make the DEX cheaper
than the HL book; this watches for that.

One Kyber request a round (the HyperEVM buy). The Elysium sell is priced from
the KNTQ loop's latest Elysium quote, scaled to the DEX amount: the two lap
sizes are within a percent or two of each other, so the price impact matches
and the quote costs nothing extra against the Kyber rate limit.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time

from confirm import Confirm

from config import BRIDGE_URL, KNTQ_HYPEREVM, PUSH_QUIET_S, USDC_HYPEREVM

log = logging.getLogger("dex")

DEX_RE = re.compile(r"^/dex(?:@\S+)?(?:\s+(off|[0-9]*\.?[0-9]+))?\s*%?\s*$", re.I)

DEFAULT_PCT = 2.0           # group message from this spread until /dex sets another
ESCALATION_PCT = 0.5        # fire again when the spread climbs this much above the last alert
NORMAL_S = 15.0             # quote cadence
SLOW_S = 30.0               # while HYPE is quoted as fast as Kyber allows
FRESH_S = 60.0              # both quotes must be at most this old for an alert
DEX_SWAP_URL = "https://kyberswap.com/swap/hyperevm/usdc-to-kntq"


def buttons() -> list[list[dict]]:
    return [[{"text": "DEX HyperEVM", "url": DEX_SWAP_URL}, {"text": "Bridge", "url": BRIDGE_URL}],
            [{"text": "Kyber KNTQ", "url": "https://kyberswap.com/swap/elysium/kntq-to-usdc"}]]


class DexScan:
    def __init__(self, cfg, markets, store, tg, push, snapshot, size, hype=None):
        self.cfg, self.markets, self.store, self.tg, self.push = cfg, markets, store, tg, push
        self.snapshot = snapshot      # callable -> KNTQ loop data (HL spread + Elysium quote)
        self.size = size              # callable -> lap size, the pin's
        self.hype = hype
        self.snap: dict = {}
        self._conf = Confirm()
        self.on_quote = None

    @property
    def rec(self) -> dict:
        return self.store.get("dex")

    @property
    def pct(self) -> float | None:
        rec = self.rec
        if rec.get("off"):
            return None
        return float(rec.get("pct") or DEFAULT_PCT)

    # ---------- loop ----------

    async def run(self, stop: asyncio.Event) -> None:
        last_logged = None
        while not stop.is_set():
            try:
                s = await self.round()
                if s is not None:
                    if self.on_quote:
                        self.on_quote()
                    cur = round(s["pct"], 1)
                    if cur != last_logged:
                        last_logged = cur
                        log.info("dex spread %+.2f%% (HL %s) | buy %.5f | sell %.2f USDC",
                                 s["pct"], f"{s['hl_pct']:+.2f}%" if s["hl_pct"] is not None else "-",
                                 s["buy_px"], s["out"])
            except Exception as exc:  # noqa: BLE001 - a bad round must not kill the loop
                log.warning("DEX round failed: %s", exc)
            wait = SLOW_S if (self.hype is not None and self.hype.fast) else NORMAL_S
            try:
                await asyncio.wait_for(stop.wait(), timeout=wait)
            except asyncio.TimeoutError:
                pass

    async def round(self) -> dict | None:
        """What a lap bought on the HyperEVM DEX makes on Elysium right now.

        None while there is no fresh Elysium quote from the KNTQ loop or Kyber
        refuses the HyperEVM quote."""
        k = self.snapshot() or {}
        now = time.time()
        if not k.get("qty") or now - (k.get("spread_ts") or 0) > FRESH_S:
            return None
        size = float(self.size())
        q = await self.markets.quote_hyperevm(USDC_HYPEREVM, KNTQ_HYPEREVM, str(int(size * 1e6)))
        if not q:
            return None
        qty = q[0] / 1e18
        if qty <= 0:
            return None
        sell_px = k["sell_used"] / k["qty"]        # Elysium USDC per KNTQ at about this size
        out = sell_px * qty
        spread = 100.0 * (out / size - 1.0)
        hl = k.get("spread") if abs((k.get("size") or 0) - size) < 0.5 else None
        self.snap = {"size": size, "ts": now, "pct": spread, "qty": qty, "out": out,
                     "buy_px": size / qty, "sell_px": sell_px, "hl_pct": hl,
                     "hl_buy_px": k.get("buy_px")}
        await self._alert(self.snap)
        return self.snap

    # ---------- alerts ----------

    async def _alert(self, s: dict) -> None:
        pct = self.pct
        if not pct:
            return
        spread, fired_at, size = s["pct"], self.rec.get("at"), s["size"]
        self._conf.add(spread)
        held = self._conf.low()      # threshold must hold 3 quotes in a row
        if held is not None and held >= pct and (fired_at is None or held >= fired_at + ESCALATION_PCT):
            self.store.update("dex", at=round(held, 3))
            hl = s["hl_pct"]
            vs = (f"HL спот зараз {hl:+.2f}%, ДЕКС краще на {spread - hl:.2f}%" if hl is not None
                  else "HL спот: немає свіжого котирування")
            loud = time.time() - (self.rec.get("pushed_ts") or 0) >= PUSH_QUIET_S
            if loud:        # one loud push an hour; the group message goes every time
                self.store.update("dex", pushed_ts=time.time())
                await self.push(f"KNTQ ДЕКС спред {spread:+.2f}%",
                                f"${size:,.0f} USDC → HyperEVM ДЕКС → {s['out']:,.2f} USDC на Elysium. {vs}.",
                                url=DEX_SWAP_URL, url_title="DEX HyperEVM")
            await self.tg.send(f"🟣 <b>KNTQ спред з HyperEVM ДЕКСу {spread:+.2f}%</b>  (поріг {pct:.2f}%)\n\n"
                               f"Купівля ДЕКС: {s['buy_px']:.5f}\n"
                               f"${size:,.0f} USDC → {s['qty']:,.0f} KNTQ → <b>{s['out']:,.2f} USDC</b> на Elysium\n"
                               f"{vs}"
                               + ("" if loud else "\n🔇 без пуша: Pushover мовчить годину після останнього"),
                               buttons())
            log.info("DEX alert at %+.2f%%", spread)
        elif fired_at is not None and spread < pct - self.cfg.clear_margin_pct:
            self.store.update("dex", at=None)
            log.info("DEX re-armed at %+.2f%%", spread)

    # ---------- text ----------

    def lines(self) -> list[str]:
        """One or two lines under the KNTQ block of the pin and /status."""
        s = self.snap
        if not s or time.time() - s["ts"] > 3 * FRESH_S:
            return ["ДЕКС HyperEVM: ⏳ немає свіжого котирування"]
        pct, spread = self.pct, s["pct"]
        mark = "🟢" if (pct and spread >= pct) else ("🟡" if spread > 0 else "🔴")
        hl = s["hl_pct"]
        tail = f" · {'краще' if spread > hl else 'гірше'} за HL на {abs(spread - hl):.2f}%" if hl is not None else ""
        return [f"{mark} ДЕКС HyperEVM: <b>{spread:+.2f}%</b> · купівля {s['buy_px']:.5f}{tail}"]

    # ---------- /dex ----------

    async def command(self, arg: str | None) -> bool:
        if arg is None:
            cur = self.pct
            await self.tg.send("\n".join(self.lines()) + "\n\n"
                               f"Алерт: {f'від <b>{cur:.2f}%</b>' if cur else 'вимкнено'}\n"
                               "<code>/dex 2</code> — поріг · <code>/dex off</code> — вимкнути", buttons())
            return False
        if arg.lower() == "off":
            self.store.update("dex", off=True, at=None)
            await self.tg.send("🔕 Алерт по спреду з HyperEVM ДЕКСу вимкнено. Спред далі видно в закріпленому.")
            return True
        pct = float(arg)
        if not 0.1 <= pct <= 50:
            await self.tg.send("Поріг має бути між 0.1% і 50%.")
            return False
        self.store.update("dex", pct=pct, off=False, at=None, pushed_ts=None)
        await self.tg.send(f"🟣 KNTQ: повідомлення в групу, коли спред HyperEVM ДЕКС → Elysium вище "
                           f"<b>{pct:.2f}%</b>. Pushover після пуша мовчить годину.")
        return True
