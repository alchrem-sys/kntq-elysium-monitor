"""KNTQ spread Base DEX -> Hyperliquid: tracking only, its own pinned message.

Lap: USDC to Base (CCTP), buy KNTQ on Base through KyberSwap (Aerodrome pools),
bridge KNTQ to HyperEVM (Chainlink CCIP, KNTQ is burn/mint on both sides),
sell it on the HyperCore book.

    spread% = HL bids for that many KNTQ, minus the HL taker fee, / USDC paid - 1

The fixed part of the route (HL withdrawal $1, CCIP fee and gas) does not scale
with size, so it is shown as an estimate in dollars next to the net, not
folded into the percentage the alerts use.

/pinbase 3000   separate pinned message for a $3000 lap
/base 1         push to whoever sent it (their own /pushover key) when the spread is >= 1%
/base off       stop those pushes; /base shows the spread and who is subscribed

The scan runs only while the pin is on or somebody is subscribed, so an idle
feature costs no Kyber requests.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time

from confirm import Confirm

from config import HYPE_SPOT_URL
from pin import _now_local

log = logging.getLogger("base")

BASE_RE = re.compile(r"^/base(?:@\S+)?(?:\s+(off|[0-9]*\.?[0-9]+))?\s*%?\s*$", re.I)
PINBASE_RE = re.compile(r"^/pinbase(?:@\S+)?(?:\s+(off|on|[0-9]*\.?[0-9]+\s*[kK]?))?\s*$", re.I)

KYBER_BASE = "https://aggregator-api.kyberswap.com/base/api/v1"
USDC_BASE = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
KNTQ_BASE = "0xb80194e3868511b8f43e1d5d6e255cd9e7c3e7dd"
SWAP_URL = "https://kyberswap.com/swap/base/usdc-to-kntq"
DEFAULT_SIZE = 3000.0
FIXED_USD = 1.6          # HL withdrawal $1 + CCIP fee and Base gas, estimate
POLL_S = 4.0             # pace while somebody watches; Kyber's own gate spaces the calls
MAX_PAUSE_S = 30.0
EDIT_S = 15.0            # pin edits; the main pin already edits every 4 s, the group allows ~20/min
FORCE_EDIT_S = 60.0
STALE_S = 60.0
ESCALATION_PCT = 0.5
CLEAR_MARGIN_PCT = 0.3
PUSH_GAP_S = 600.0       # one person gets at most one push per 10 min


def sell_into(bids: list, qty: float) -> tuple[float, float] | None:
    """(USDC for selling `qty` into the bids, worst price touched). None if the book is too thin."""
    left, got = qty, 0.0
    for level in bids:
        px, sz = float(level["px"]), float(level["sz"])
        take = min(left, sz)
        got += take * px
        left -= take
        if left <= 1e-9:
            return got, px
    return None


class BaseScan:
    def __init__(self, cfg, markets, core, store, tg, pushover=None):
        self.cfg, self.markets, self.core = cfg, markets, core
        self.store, self.tg, self.push = store, tg, pushover
        self.snap: dict = {}
        self._conf = Confirm()
        self._pause = POLL_S
        self._last_text = ""
        self._last_edit = 0.0

    # ---------- settings ----------

    @property
    def rec(self) -> dict:
        return self.store.get("base")

    @property
    def size(self) -> float:
        return float(self.rec.get("size") or DEFAULT_SIZE)

    @property
    def subs(self) -> dict:
        return dict(self.rec.get("subs") or {})

    @property
    def active(self) -> bool:
        return bool(self.rec.get("on")) or bool(self.subs)

    # ---------- loop ----------

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            wait = POLL_S
            if self.active:
                try:
                    s = await self.round()
                    self._pause = max(POLL_S, self._pause * 0.85) if s else min(MAX_PAUSE_S, self._pause * 2)
                    wait = self._pause
                    if self.rec.get("on"):
                        await self._maybe_publish()
                except Exception as exc:  # noqa: BLE001 - a bad round must not kill the loop
                    log.warning("base round failed: %s", exc)
                    wait = MAX_PAUSE_S
            try:
                await asyncio.wait_for(stop.wait(), timeout=wait)
            except asyncio.TimeoutError:
                pass

    async def round(self) -> dict | None:
        size = self.size
        q = await self.markets.quote_elysium(USDC_BASE, KNTQ_BASE, str(int(size * 1e6)), soft=True, base=KYBER_BASE)
        if not q:
            return None
        qty = q[0] / 1e18
        sides = await self.core.sides()
        if not sides or qty <= 0:
            return None
        sold = sell_into(sides[0], qty)
        if not sold:
            return None
        gross, worst = sold
        out = gross * (1 - self.cfg.taker_fee_pct / 100.0)
        spread = (out / size - 1) * 100
        self.snap = {"ts": time.time(), "size": size, "qty": qty, "buy_px": size / qty, "sell_px": gross / qty,
                     "worst": worst, "hl_bid": float(sides[0][0]["px"]), "out": out, "pct": spread,
                     "net": out - size - FIXED_USD}
        await self._alerts(self.snap)
        return self.snap

    # ---------- per-person pushes ----------

    async def _alerts(self, s: dict) -> None:
        subs, changed, now = self.subs, False, time.time()
        self._conf.add(s["pct"])
        held = self._conf.low()      # threshold must hold 3 quotes in a row
        for uid, sub in subs.items():
            pct, at = float(sub["pct"]), sub.get("at")
            if held is not None and held >= pct and (at is None or held >= at + ESCALATION_PCT):
                sub["at"] = round(held, 3)
                changed = True
                if now - float(sub.get("pushed") or 0) < PUSH_GAP_S or self.push is None:
                    continue
                sub["pushed"] = now
                await self.push.send(f"KNTQ Base→HL {s['pct']:+.2f}%",
                                     f"${s['size']:,.0f}: купівля на Base {s['buy_px']:.5f} → HL {s['sell_px']:.5f}, "
                                     f"≈ ${s['net']:+,.2f} чистими після мостів",
                                     url=SWAP_URL, url_title="Kyber Base", only=uid)
                log.info("base push to %s at %+.2f%%", uid, s["pct"])
            elif at is not None and s["pct"] < pct - CLEAR_MARGIN_PCT:
                sub["at"] = None
                changed = True
        if changed:
            self.store.update("base", subs=subs)

    # ---------- pin ----------

    def render(self) -> str:
        s = self.snap
        lines = [f"🔵 <b>KNTQ: Base ДЕКС → HL</b> · ${self.size:,.0f}"]
        if not s:
            lines.append("⏳ чекаю перше котирування")
        else:
            age = time.time() - s["ts"]
            mark = "🟢" if s["pct"] >= 1 else ("🟡" if s["pct"] > 0 else "🔴")
            lines += [f"{mark} Спред <b>{s['pct']:+.2f}%</b> · чистими ≈ <b>${s['net']:+,.2f}</b>",
                      f"Купівля на Base: {s['buy_px']:.5f} ({s['qty']:,.0f} KNTQ)",
                      f"Продаж на HL: {s['sell_px']:.5f} (бід {s['hl_bid']:.5f}, до {s['worst']:.5f})",
                      f"Мости й газ ≈ ${FIXED_USD:g} (вивід HL $1, CCIP), тейкер HL {self.cfg.taker_fee_pct:g}%"]
            if age > STALE_S:
                lines.append(f"⚠️ котирування {age:.0f} с тому")
        n = len(self.subs)
        lines.append(f"🕐 {_now_local()}" + (f" · пуш від порогу: {n}" if n else ""))
        return "\n".join(lines)

    def _buttons(self) -> dict:
        return {"inline_keyboard": [[{"text": "Kyber Base", "url": SWAP_URL}, {"text": "Hype Spot", "url": HYPE_SPOT_URL}]]}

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
                log.warning("base pin edit failed (%s); will retry", desc)
                return
        r = await self.tg.call("sendMessage", text=text, parse_mode="HTML", disable_web_page_preview=True,
                               disable_notification=True, reply_markup=self._buttons())
        if not r.get("ok"):
            log.warning("base pin send failed: %s", r.get("description"))
            return
        mid = r["result"]["message_id"]
        p = await self.tg.call("pinChatMessage", message_id=mid, disable_notification=True)
        if not p.get("ok"):
            log.warning("base pin failed (bot needs 'Pin messages' right): %s", p.get("description"))
        self.store.update("base", message_id=mid)
        await self.store.save_settings()
        log.info("pinned base spread message %s", mid)

    # ---------- commands ----------

    async def pin_command(self, arg: str | None) -> bool:
        arg = (arg or "").strip().lower()
        if arg == "off":
            mid = self.rec.get("message_id")
            if mid:
                await self.tg.call("unpinChatMessage", message_id=mid)
            self.store.update("base", on=False, message_id=None)
            await self.tg.send("🔵 Закріплений спред Base вимкнено.")
            return True
        if arg and arg != "on":
            raw = arg.replace(" ", "")
            size = float(raw[:-1]) * 1000 if raw.endswith("k") else float(raw)
            if not 100 <= size <= 200_000:
                await self.tg.send("Сума від $100 до $200k, напр. <code>/pinbase 3000</code>")
                return False
            self.store.update("base", size=size)
            self.snap = {}
        old = self.rec.get("message_id")
        if old and not arg:
            await self.tg.call("unpinChatMessage", message_id=old)
            self.store.update("base", message_id=None)
        self.store.update("base", on=True)
        if self.snap.get("size") != self.size:
            try:
                await self.round()
            except Exception as exc:  # noqa: BLE001
                log.warning("base first quote failed: %s", exc)
        await self._maybe_publish(force=True)
        return True

    async def command(self, arg: str | None, uid: str, name: str) -> bool:
        if arg is None:
            s, n = self.snap, len(self.subs)
            mine = self.subs.get(uid)
            head = (f"🔵 KNTQ Base → HL (${self.size:,.0f}): <b>{s['pct']:+.2f}%</b>, ≈ ${s['net']:+,.2f} чистими"
                    if s else "🔵 KNTQ Base → HL: котирування ще нема"
                    + ("" if self.active else " (скан вимкнено: /pinbase 3000 або /base 1)"))
            await self.tg.send(f"{head}\n"
                               + (f"{name}, тобі пуш від <b>{mine['pct']:g}%</b>\n" if mine else "")
                               + f"Підписано на пуш: {n}\n"
                               "<code>/base 1</code> — мені пуш від 1% · <code>/base off</code> — вимкнути · "
                               "<code>/pinbase 3000</code> — окремий закріп")
            return False
        subs = self.subs
        if arg.lower() == "off":
            subs.pop(uid, None)
            self.store.update("base", subs=subs)
            await self.tg.send(f"🔕 {name}, пуші по спреду Base вимкнено.")
            return True
        pct = float(arg)
        if not 0.1 <= pct <= 50:
            await self.tg.send("Поріг від 0.1% до 50%.")
            return False
        subs[uid] = {"pct": pct, "at": None, "pushed": 0}
        self.store.update("base", subs=subs)
        has_key = self.push is not None and uid in self.push.users()
        await self.tg.send(f"🔵 {name}, пуш прийде тобі, коли спред KNTQ Base → HL буде від <b>{pct:g}%</b> "
                           f"(на ${self.size:,.0f}, далі на кожні +{ESCALATION_PCT:g}%, не частіше раз на 10 хв)."
                           + ("" if has_key else "\n⚠️ У тебе не задано Pushover: напиши боту в лс "
                                                 "<code>/pushover USER_KEY</code>, інакше пуш не дійде."))
        return True
