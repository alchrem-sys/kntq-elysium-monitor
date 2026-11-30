"""HYPE spread from HyperCore spot to Elysium: buy HYPE on the HyperCore book
(taker fee), bridge, sell it for USDC on Elysium.

HYPE is Elysium's native coin, so KyberSwap takes the native placeholder.

The scan runs in its own loop. By default (max pull, the hype record's "max"
flag, on unless /maxpull off) it quotes as fast as Kyber lets it: the pause
shrinks after every answered quote and doubles after a refusal. With max pull
off it quotes every NORMAL_S seconds, and goes fast for an hour after the
spread touches FAST_TRIGGER_PCT. When Kyber refuses, the last Kyber price
is kept and priced against a fresh HyperCore book, so the numbers never go
blank; alerts only fire on a fresh Kyber quote.

Net profit is for a full lap of HYPE_SIZE dollars: HL taker fee, the Kyber
sell, the USDC route back (Elysium -> Base -> Arbitrum -> CCTP to HL) and gas,
with the route costs measured on the owner's laps of 2026-11-23.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time

from confirm import Confirm

from config import (BRIDGE_URL, HYPE_USDC_SPOT_URL, KYBER_HYPE_URL, KYBER_NATIVE, PUSH_QUIET_S,
                    USDC_ELYSIUM)

log = logging.getLogger("hype")

HYPE_RE = re.compile(r"^/hype(?:@\S+)?(?:\s+((?:rev\s+)?(?:off|[0-9]*\.?[0-9]+)))?\s*%?\s*$", re.I)
MAXPULL_RE = re.compile(r"^/maxpull(?:@\S+)?(?:\s+(off))?\s*$", re.I)

HYPE_SIZE = 7000.0          # lap size the spread and the profit are quoted for
TAKER_FEE_PCT = 0.07        # HL spot taker fee on the owner's fills
ROUTE_PCT = 0.028           # Elysium -> Base 0.023% + Base -> Arbitrum 0.005%
ROUTE_FLAT_USD = 0.20       # CCTP Arbitrum -> HL
GAS_USD = 0.40              # Elysium swap + HyperEVM bridge + approvals, per lap

ESCALATION_PCT = 0.5        # fire again when the spread climbs this much above the last alert
DEFAULT_PCT = 0.5           # forward alert threshold until /hype sets another
REV_DEFAULT_PCT = 4.0       # reverse alert: spread at or below minus this
REV_ESCALATION_PCT = 1.0    # fire again when the reverse spread deepens this much

NORMAL_S = 20.0             # quote cadence outside fast mode
FAST_TRIGGER_PCT = 0.4      # spread that switches fast mode on
FAST_HOLD_S = 3600.0        # fast mode lasts this long after the last trigger
FAST_MIN_S = 1.3            # never ask Kyber faster than this
FAST_MAX_S = 20.0           # ceiling of the back-off while Kyber refuses
FRESH_S = 60.0              # an alert needs a Kyber quote at most this old


def buttons() -> list[list[dict]]:
    return [[{"text": "HYPE Spot", "url": HYPE_USDC_SPOT_URL}, {"text": "Bridge", "url": BRIDGE_URL}],
            [{"text": "Kyber HYPE", "url": KYBER_HYPE_URL}]]


def net_usd(cost: float, usdc_out: float) -> float:
    """Dollars a lap leaves after the route back and gas."""
    return usdc_out * (1 - ROUTE_PCT / 100) - ROUTE_FLAT_USD - GAS_USD - cost


class HypeScan:
    def __init__(self, cfg, core, markets, store, tg, push):
        self.cfg, self.core, self.markets = cfg, core, markets
        self.store, self.tg, self.push = store, tg, push
        self.snap: dict = {}
        self._conf = Confirm()
        self.fast_until = 0.0
        self.fast_reason = ""
        self._pause = FAST_MIN_S
        self._rate: tuple[float, float] | None = None   # (USDC per HYPE on Kyber, when)
        self.on_quote = None                             # called after every reading (pin kick)

    @property
    def rec(self) -> dict:
        return self.store.get("hype")

    @property
    def pct(self) -> float | None:
        """Forward alert threshold; None when switched off."""
        rec = self.rec
        if rec.get("off"):
            return None
        return float(rec.get("pct") or DEFAULT_PCT)

    @property
    def rev_pct(self) -> float | None:
        """Reverse alert depth (positive number, fires at -rev_pct); None when off."""
        rec = self.rec
        if rec.get("rev_off"):
            return None
        return float(rec.get("rev_pct") or REV_DEFAULT_PCT)

    @property
    def always(self) -> bool:
        """Max pull: quote KNTQ and HYPE as fast as Kyber allows, all the time (default on)."""
        return self.store.get("hype").get("max", True) is not False

    @property
    def fast(self) -> bool:
        return self.always or time.time() < self.fast_until

    def go_fast(self, reason: str) -> None:
        if not self.fast:
            self._pause = FAST_MIN_S
            log.info("HYPE fast quoting on (%s)", reason)
        self.fast_until, self.fast_reason = time.time() + FAST_HOLD_S, reason

    # ---------- loop ----------

    async def run(self, stop: asyncio.Event) -> None:
        last_logged = None
        while not stop.is_set():
            fresh = False
            try:
                s = await self.round()
                fresh = bool(s and s["fresh"])
                if s is not None:
                    if self.on_quote:
                        self.on_quote()
                    cur = round(s["pct"], 1)
                    if fresh and cur != last_logged:
                        last_logged = cur
                        log.info("hype spread %+.2f%% net %+.2f$ | buy %.3f | sell %.2f USDC%s",
                                 s["pct"], s["net"], s["buy_px"], s["out"], " [fast]" if self.fast else "")
            except Exception as exc:  # noqa: BLE001 - a bad round must not kill the loop
                log.warning("HYPE round failed: %s", exc)
            if self.fast:
                # Find the fastest pace Kyber tolerates: speed up on answers, back off on refusals.
                self._pause = max(FAST_MIN_S, self._pause * 0.85) if fresh else min(FAST_MAX_S, self._pause * 2)
                wait = self._pause
            else:
                wait = NORMAL_S
            try:
                await asyncio.wait_for(stop.wait(), timeout=wait)
            except asyncio.TimeoutError:
                pass

    async def round(self, size: float = HYPE_SIZE) -> dict | None:
        """What a lap of `size` dollars makes right now.

        None only when the HyperCore book is out too; a Kyber refusal reuses the
        last Kyber price against the fresh book."""
        sides = await self.core.sides()
        if sides is None:
            return None
        bought = self.core.buy_from(sides[1], size, TAKER_FEE_PCT)
        if not bought:
            return None
        qty, cost = bought
        q = await self.markets.quote_elysium(KYBER_NATIVE, USDC_ELYSIUM, str(int(qty * 1e18)), soft=True)
        now = time.time()
        if q:
            usdc = q[0] / 1e6
            self._rate = (usdc / qty, now)
        elif self._rate is not None:
            usdc = self._rate[0] * qty      # Kyber cooling down: last price, fresh HL book
        else:
            return None
        spread = 100.0 * (usdc / cost - 1.0)
        self.snap = {"size": size, "ts": now, "kyber_ts": self._rate[1], "fresh": bool(q),
                     "pct": spread, "buy_px": cost / qty, "sell_px": usdc / qty, "out": usdc,
                     "qty": qty, "cost": cost, "net": net_usd(cost, usdc)}
        if q:
            if spread >= FAST_TRIGGER_PCT:
                self.go_fast(f"спред {spread:+.2f}%")
            await self._alert(self.snap)
        return self.snap

    # ---------- alerts ----------

    async def _alert(self, s: dict) -> None:
        if time.time() - s["kyber_ts"] > FRESH_S:
            return
        self._conf.add(s["pct"])
        await self._alert_forward(s)
        await self._alert_reverse(s)

    async def _alert_forward(self, s: dict) -> None:
        pct = self.pct
        if not pct:
            return
        spread, fired_at, size = s["pct"], self.rec.get("at"), s["size"]
        held = self._conf.low()      # threshold must hold 3 quotes in a row
        if held is not None and held >= pct and (fired_at is None or held >= fired_at + ESCALATION_PCT):
            self.store.update("hype", at=round(held, 3))
            loud = time.time() - (self.rec.get("pushed_ts") or 0) >= PUSH_QUIET_S
            if loud:        # one loud push an hour; the message below is sent every time
                self.store.update("hype", pushed_ts=time.time())
                await self.push(f"HYPE спред {spread:+.2f}%",
                                f"${size:,.0f} → {s['out']:,.2f} USDC на Elysium, "
                                f"чистими {s['net']:+,.2f}$. Поріг {pct:.2f}%.",
                                url=HYPE_USDC_SPOT_URL, url_title="HYPE Spot")
            await self.tg.send(f"📈 <b>HYPE спред {spread:+.2f}%</b>  (поріг {pct:.2f}%)\n\n"
                               f"Купівля HL {s['buy_px']:.3f} (з комісією)\n"
                               f"${size:,.0f} → {s['qty']:,.2f} HYPE → <b>{s['out']:,.2f} USDC</b> на Elysium\n"
                               f"Чистими <b>{s['net']:+,.2f}$</b> (з комісіями і дорогою назад)"
                               + ("" if loud else "\n🔇 без пуша: Pushover мовчить годину після останнього"),
                               buttons())
            log.info("HYPE alert at %+.2f%%", spread)
        elif fired_at is not None and spread < pct - self.cfg.clear_margin_pct:
            self.store.update("hype", at=None)
            log.info("HYPE re-armed at %+.2f%%", spread)

    async def _alert_reverse(self, s: dict) -> None:
        """HYPE much cheaper on Elysium than on HL: a group message for everyone and a push."""
        rev = self.rev_pct
        if not rev:
            return
        spread, fired_at = s["pct"], self.rec.get("rev_at")
        held = self._conf.high()     # must stay below -rev 3 quotes in a row
        if held is not None and held <= -rev and (fired_at is None or held <= fired_at - REV_ESCALATION_PCT):
            self.store.update("hype", rev_at=round(held, 3))
            loud = time.time() - (self.rec.get("rev_pushed_ts") or 0) >= PUSH_QUIET_S
            if loud:
                self.store.update("hype", rev_pushed_ts=time.time())
                await self.push(f"HYPE обернений спред {spread:+.2f}%",
                                f"На Elysium HYPE дешевший, ніж на HL: {s['sell_px']:.3f} проти "
                                f"{s['buy_px']:.3f}. Поріг −{rev:.1f}%.",
                                url=KYBER_HYPE_URL, url_title="Kyber HYPE")
            await self.tg.send(f"🔻 <b>HYPE обернений спред {spread:+.2f}%</b>  (поріг −{rev:.1f}%)\n\n"
                               f"Elysium: {s['sell_px']:.3f}\n"
                               f"HL (купівля з комісією): {s['buy_px']:.3f}\n"
                               f"HYPE на Elysium дешевший на {-spread:.2f}%"
                               + ("" if loud else "\n🔇 без пуша: Pushover мовчить годину після останнього"),
                               buttons())
            log.info("HYPE reverse alert at %+.2f%%", spread)
        elif fired_at is not None and spread > -rev + self.cfg.clear_margin_pct:
            self.store.update("hype", rev_at=None)
            log.info("HYPE reverse re-armed at %+.2f%%", spread)

    # ---------- text ----------

    def lines(self) -> list[str]:
        """Block for the pinned message, /status and /hype."""
        s = self.snap
        if not s:
            return ["<b>HYPE спред</b>", "⏳ рахую перше котирування…"]
        pct, rev, spread = self.pct, self.rev_pct, s["pct"]
        mark = ("🟢" if (pct and spread >= pct) else "🔻" if (rev and spread <= -rev)
                else "🟡" if spread > 0 else "🔴")
        out = [f"<b>HYPE спред · ${s['size']:,.0f}</b>",
               f"{mark} <b>{spread:+.2f}%</b>  →  чистими <b>{s['net']:+,.2f}$</b>",
               f"Купівля HL: {s['buy_px']:.3f} (з комісією) → {s['qty']:,.2f} HYPE",
               f"Продаж Elysium: {s['sell_px']:.3f} → {s['out']:,.2f} USDC"]
        if self.always:
            out.append("⚡ максимальний пул: KNTQ і HYPE котирую так часто, як дає Kyber")
        elif self.fast:
            left = (self.fast_until - time.time()) / 60
            out.append(f"⚡ часті котирування ще {left:.0f} хв ({self.fast_reason})")
        return out

    # ---------- commands ----------

    async def command(self, arg: str | None, out=None) -> bool:
        out = out or self.tg
        cur, rev = self.pct, self.rev_pct
        if arg is None:
            state = f"пуш від <b>{cur:.2f}%</b>" if cur else "пуш вимкнено"
            rstate = f"від <b>−{rev:.1f}%</b>" if rev else "вимкнено"
            await out.send("\n".join(self.lines()) + f"\n\nАлерт: {state}\nОбернений: {rstate}\n"
                           "<code>/hype 0.5</code> — поріг · <code>/hype off</code>\n"
                           "<code>/hype rev 4</code> — обернений · <code>/hype rev off</code>\n"
                           "<code>/maxpull</code> · <code>/maxpull off</code> — максимальний пул завжди / звичайний темп",
                           buttons())
            return False
        words = arg.lower().split()
        if words[0] == "rev":
            val = words[1] if len(words) > 1 else ""
            if val == "off":
                self.store.update("hype", rev_off=True, rev_at=None)
                await self.tg.send("🔕 Алерт по оберненому спреду HYPE вимкнено.")
                return True
            try:
                depth = abs(float(val))
            except ValueError:
                await out.send("Формат: <code>/hype rev 4</code> або <code>/hype rev off</code>")
                return False
            if not 0.5 <= depth <= 50:
                await out.send("Поріг оберненого спреду: від 0.5% до 50%.")
                return False
            self.store.update("hype", rev_pct=depth, rev_off=False, rev_at=None, rev_pushed_ts=None)
            await self.tg.send(f"🔻 HYPE: повідомлення в групу і пуш, коли на Elysium HYPE дешевший "
                               f"за HL на <b>{depth:.1f}%</b> і більше (спред ≤ −{depth:.1f}%).")
            return True
        if words[0] == "off":
            self.store.update("hype", off=True, at=None)
            await self.tg.send("🔕 Алерт по HYPE вимкнено. Спред далі видно в закріпленому і в /hype.")
            return True
        pct = float(words[0])
        if not 0.1 <= pct <= 50:
            await out.send("Поріг має бути між 0.1% і 50%.")
            return False
        self.store.update("hype", pct=pct, off=False, at=None, pushed_ts=None)
        await self.tg.send(f"👁 HYPE: повідомлення в групу і пуш, коли спред HL → Elysium вище "
                           f"<b>{pct:.2f}%</b>. Pushover після пуша мовчить годину, повідомлення йдуть далі.")
        return True

    async def maxpull(self, arg: str | None) -> None:
        if arg and arg.lower() == "off":
            self.store.update("hype", max=False)
            self.fast_until = 0.0
            await self.tg.send("⏹ Максимальний пул вимкнено: KNTQ у звичайному темпі, HYPE раз на "
                               f"{NORMAL_S:.0f} с (на годину пришвидшується, коли спред HYPE торкнеться "
                               f"{FAST_TRIGGER_PCT:g}%). <code>/maxpull</code> — увімкнути назад.")
            return
        self.store.update("hype", max=True)
        self._pause = FAST_MIN_S
        await self.tg.send("⚡ <b>Максимальний пул увімкнено, і він не вимикається сам.</b>\n"
                           f"KNTQ і HYPE котирую так часто, як дає Kyber: пауза від {FAST_MIN_S:g} с, "
                           "після відмови подвоюється і знову скорочується. Коли Kyber відмовляє, беру його "
                           "останню ціну зі свіжим стаканом HL. <code>/maxpull off</code> — звичайний темп.")
