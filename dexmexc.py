"""Elysium DEX <-> MEXC spot spread for one token: tracking only, its own pinned message.

One DexMexcScan per token (Spec below): MONTRA both ways, LIQUIDV only DEX -> MEXC.
    DEX -> MEXC: buy the token with USDC on Elysium (KyberSwap), sell into MEXC bids
    MEXC -> DEX: buy from MEXC asks with USDT, sell on Elysium (KyberSwap)

    spread% = dollars out (minus MEXC taker fee) / dollars in - 1

Deposit/withdrawal fees and gas do not scale with size and are not included.

DEX quotes do not use KyberSwap: Kyber's rate limit is kept for KNTQ, HYPE and Base
(owner's call, 2026-12-01). Order: OpenOcean (it answers 403 to Railway's IP, so after
a 403 it is skipped for 30 min), then Relay (same-chain swap quote, its 0.15% fee is
already taken out, so slightly conservative), then LI.FI (only 75 quotes / 2 h without
a key). All three were within 0.1-0.3% of Kyber on these tokens when checked.

Alert: when a direction holds the threshold (default 20%) for 3 quotes in a row the
group gets a message with buttons and everyone with a /pushover key gets a push;
again on every further +5%, at most once per 10 min, re-armed 2% below the threshold.

MEXC deposit/withdrawal status comes from /api/v3/capital/config/getall, which needs a
key (MEXC_API_KEY / MEXC_API_SECRET, read-only is enough). A change of either flag on
any network goes to the group and to Pushover.

/pin<name> 500  separate pinned message for a $500 lap (/pin<name> off)
/<name> 20      alert threshold in %; /<name> off disables; /<name> shows the state
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import math
import os
import re
import time
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx

from confirm import Confirm
from pin import _now_local

log = logging.getLogger("dexmexc")

USDC_ELYSIUM = "0xb47c4C8F73F009CC0C0d3f92B388d13E293F0B65"
MEXC_DEPTH = "https://api.mexc.com/api/v3/depth"
MEXC_CONFIG = "https://api.mexc.com/api/v3/capital/config/getall"
STATUS_S = 60.0
MEXC_TAKER_PCT = 0.05
POLL_S = 6.0               # Relay allows ~50 quotes a minute; MONTRA pinned uses 2 per round
ALERT_ONLY_POLL_S = 15.0   # no pin: alert-only pace (OpenOcean/LI.FI, not Kyber)
OPENOCEAN = "https://open-api.openocean.finance/v4/99901/quote"     # 99901 = Elysium
LIFI = "https://li.quest/v1/quote"
RELAY = "https://api.relay.link/quote"
OO_SKIP_S = 1800.0
_oo_skip_until = 0.0
AGG_GAP_S = 1.1            # own pace for these two public APIs, shared by MONTRA and LIQUIDV
_agg_lock = asyncio.Lock()
_agg_next = 0.0
QUOTER = "0x42695f711001a2a0bc1191a71b8f9f50e60c3d22"   # any address: LI.FI wants a fromAddress for a quote
MAX_PAUSE_S = 30.0
EDIT_S = 15.0
FORCE_EDIT_S = 60.0
STALE_S = 60.0
DEFAULT_ALERT_PCT = 20.0
ESCALATION_PCT = 5.0
CLEAR_MARGIN_PCT = 2.0
PUSH_GAP_S = 600.0
DIR_NAMES = {"dm": "ДЕКС → MEXC", "md": "MEXC → ДЕКС"}


@dataclass(frozen=True)
class Spec:
    key: str            # store field and command name: /<key>, /pin<key>
    coin: str           # MEXC coin and display name
    token: str          # Elysium token address
    decimals: int
    dirs: tuple         # ("dm",) or ("dm", "md")
    size: float         # default lap size in $
    icon: str

    @property
    def symbol(self) -> str:
        return f"{self.coin}USDT"

    @property
    def mexc_url(self) -> str:
        return f"https://www.mexc.com/exchange/{self.coin}_USDT"

    @property
    def kyber_buy(self) -> str:
        return f"https://kyberswap.com/swap/elysium?inputCurrency={USDC_ELYSIUM}&outputCurrency={self.token}"

    @property
    def kyber_sell(self) -> str:
        return f"https://kyberswap.com/swap/elysium?inputCurrency={self.token}&outputCurrency={USDC_ELYSIUM}"

    def cmd_re(self):
        return re.compile(rf"^/{self.key}(?:@\S+)?(?:\s+(off|[0-9]*\.?[0-9]+))?\s*%?\s*$", re.I)

    def pin_re(self):
        return re.compile(rf"^/pin{self.key}(?:@\S+)?(?:\s+(off|on|[0-9]*\.?[0-9]+\s*[kK]?))?\s*$", re.I)


MONTRA = Spec("montra", "MONTRA", "0x063f7cc5339f92a5fd7baf3d22233044fda1f327", 18, ("dm", "md"), 500.0, "🟣")
# LIQUIDV on Elysium (symbol() LiquidV, 18 decimals; MEXC lists this contract), only DEX -> MEXC wanted.
LIQUIDV = Spec("liquidv", "LIQUIDV", "0xd12609Ddb1CD18280C7C14fB2CB5091CFEa37f2D", 18, ("dm",), 100.0, "🟠")
SPECS = (MONTRA, LIQUIDV)


def fp(px: float) -> str:
    """Price with 4 significant digits (MONTRA 0.02953, LIQUIDV 0.002829)."""
    return f"{px:.4g}" if px >= 1 else f"{px:.{max(4, 3 - int(math.floor(math.log10(px))))}f}" if px > 0 else "0"


def walk(levels: list, qty: float | None = None, usd: float | None = None) -> tuple[float, float, float] | None:
    """Walk a MEXC side ([[px, sz], ...]). Give qty to sell (bids) or usd to spend (asks).
    Returns (qty, usd, worst px), None if the book is too thin."""
    left_q, left_u, got_q, got_u = qty, usd, 0.0, 0.0
    for px_s, sz_s in levels:
        px, sz = float(px_s), float(sz_s)
        if qty is not None:
            take = min(left_q, sz)
            left_q -= take
            got_q += take
            got_u += take * px
            if left_q <= 1e-9:
                return got_q, got_u, px
        else:
            take = min(left_u / px, sz)
            left_u -= take * px
            got_q += take
            got_u += take * px
            if left_u <= 1e-6:
                return got_q, got_u, px
    return None


class DexMexcScan:
    def __init__(self, spec: Spec, cfg, markets, http: httpx.AsyncClient, store, tg, pushover=None):
        self.sp = spec
        self.cmd_re, self.pin_re = spec.cmd_re(), spec.pin_re()
        self.cfg, self.markets, self.http = cfg, markets, http
        self.store, self.tg, self.push = store, tg, pushover
        self.snap: dict = {}
        self._pause = POLL_S
        self._last_text = ""
        self._last_edit = 0.0
        self.key = os.environ.get("MEXC_API_KEY", "").strip()
        self.secret = os.environ.get("MEXC_API_SECRET", "").strip()
        self.nets: dict | None = None      # network -> {"dep": bool, "wd": bool}
        self.nets_err = ""
        self._status_at = 0.0
        self._alert_at: float | None = None
        self._conf = {k: Confirm() for k in spec.dirs}
        self._alert_ts = 0.0

    @property
    def rec(self) -> dict:
        return self.store.get(self.sp.key)

    @property
    def size(self) -> float:
        return float(self.rec.get("size") or self.sp.size)

    @property
    def threshold(self) -> float | None:
        """Alert threshold in %, None when alerts are off."""
        if self.rec.get("alert_off"):
            return None
        return float(self.rec.get("alert") or DEFAULT_ALERT_PCT)

    @property
    def active(self) -> bool:
        return bool(self.rec.get("on")) or self.threshold is not None

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            wait = POLL_S
            if self.key and time.monotonic() - self._status_at >= STATUS_S:
                self._status_at = time.monotonic()
                try:
                    await self.check_status()
                except Exception as exc:  # noqa: BLE001
                    log.warning("%s status failed: %s", self.sp.key, exc)
            if self.active:
                try:
                    s = await self.round()
                    self._pause = max(POLL_S, self._pause * 0.85) if s else min(MAX_PAUSE_S, self._pause * 2)
                    wait = self._pause if self.rec.get("on") else max(self._pause, ALERT_ONLY_POLL_S)
                    if self.rec.get("on"):
                        await self._maybe_publish()
                except Exception as exc:  # noqa: BLE001 - a bad round must not kill the loop
                    log.warning("%s round failed: %s", self.sp.key, exc)
                    wait = MAX_PAUSE_S
            try:
                await asyncio.wait_for(stop.wait(), timeout=wait)
            except asyncio.TimeoutError:
                pass

    async def _book(self) -> dict | None:
        try:
            r = await self.http.get(MEXC_DEPTH, params={"symbol": self.sp.symbol, "limit": 100}, timeout=10)
            if r.is_success:
                j = r.json()
                if j.get("bids") and j.get("asks"):
                    return j
            log.warning("MEXC depth %s: %s", r.status_code, r.text[:120])
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("MEXC depth error: %s", exc)
        return None

    async def _config(self) -> list | None:
        q = urlencode({"recvWindow": 10000, "timestamp": int(time.time() * 1000)})
        sig = hmac.new(self.secret.encode(), q.encode(), hashlib.sha256).hexdigest()
        r = await self.http.get(f"{MEXC_CONFIG}?{q}&signature={sig}", timeout=15,
                                headers={"X-MEXC-APIKEY": self.key, "Content-Type": "application/json"})
        if not r.is_success:
            self.nets_err = f"MEXC {r.status_code}: {r.text[:80]}"
            log.warning("MEXC config %s: %s", r.status_code, r.text[:160])
            return None
        self.nets_err = ""
        return r.json()

    async def check_status(self) -> None:
        coins = await self._config()
        if coins is None:
            return
        coin = next((c for c in coins if str(c.get("coin", "")).upper() == self.sp.coin), None)
        if coin is None:
            self.nets_err = f"{self.sp.coin} нема в списку монет MEXC"
            return
        nets = {}
        for n in coin.get("networkList") or []:
            name = n.get("netWork") or n.get("network") or n.get("name") or "?"
            nets[name] = {"dep": bool(n.get("depositEnable")), "wd": bool(n.get("withdrawEnable"))}
        old = self.nets if self.nets is not None else self.rec.get("nets")
        self.nets = nets
        if old is None:
            self.store.update(self.sp.key, nets=nets)
            log.info("%s MEXC status first read: %s", self.sp.key, nets)
            return
        changes = []
        for name, now in nets.items():
            was = old.get(name) or {}
            for k, label in (("dep", "депозит"), ("wd", "вивід")):
                if was.get(k) is not None and was.get(k) != now[k]:
                    changes.append(f"{'✅' if now[k] else '⛔️'} {label} {self.sp.coin} ({name}) "
                                   f"{'ВІДКРИЛИ' if now[k] else 'ЗАКРИЛИ'}")
        if changes or nets != old:
            self.store.update(self.sp.key, nets=nets)
            await self.store.save_settings()
        if changes:
            body = "\n".join(changes)
            log.info("%s MEXC status change: %s", self.sp.key, body)
            await self.tg.send(f"{self.sp.icon} <b>MEXC {self.sp.coin}</b>\n{body}", self._buttons()["inline_keyboard"])
            if self.push is not None:
                await self.push.send(f"MEXC {self.sp.coin}: " + changes[0].split(" ", 1)[1],
                                     body, url=self.sp.mexc_url, url_title=f"MEXC {self.sp.coin}/USDT")

    def status_line(self) -> str:
        if not self.key:
            return "Депи MEXC: нема ключа (MEXC_API_KEY / MEXC_API_SECRET)"
        if self.nets is None:
            return f"Депи MEXC: {self.nets_err or 'перевіряю'}"
        if not self.nets:
            return "Депи MEXC: мереж нема"
        parts = [f"{name}: деп {'✅' if v['dep'] else '⛔️'} вивід {'✅' if v['wd'] else '⛔️'}"
                 for name, v in self.nets.items()]
        return "Депи MEXC · " + " · ".join(parts) + (f" ({self.nets_err})" if self.nets_err else "")

    async def _agg(self, url: str, params: dict, post: bool = False) -> dict | None:
        global _agg_next, _oo_skip_until
        async with _agg_lock:
            now = time.monotonic()
            if now < _agg_next:
                await asyncio.sleep(_agg_next - now)
            _agg_next = time.monotonic() + AGG_GAP_S
            try:
                if post:
                    r = await self.http.post(url, json=params, timeout=15)
                else:
                    r = await self.http.get(url, params=params, timeout=15)
                if r.is_success:
                    return r.json()
                if url == OPENOCEAN and r.status_code in (401, 403):
                    _oo_skip_until = time.monotonic() + OO_SKIP_S
                    log.warning("OpenOcean %s for this IP: skipped for %.0f min", r.status_code, OO_SKIP_S / 60)
                    return None
                log.warning("%s quote %s: %s", url.split("/")[2], r.status_code, r.text[:120])
            except (httpx.HTTPError, ValueError) as exc:
                log.warning("%s quote error: %s", url.split("/")[2], exc)
        return None

    async def quote(self, token_in: str, token_out: str, raw: str) -> tuple[int, str] | None:
        """Raw amount out on Elysium and which aggregator gave it: OpenOcean, Relay, LI.FI."""
        if time.monotonic() >= _oo_skip_until:
            j = await self._agg(OPENOCEAN, {"inTokenAddress": token_in, "outTokenAddress": token_out,
                                            "amountDecimals": raw, "gasPriceDecimals": "1000000000"})
            out = ((j or {}).get("data") or {}).get("outAmount")
            if out and int(out) > 0:
                return int(out), "OpenOcean"
        j = await self._agg(RELAY, {"user": QUOTER, "originChainId": 99901, "destinationChainId": 99901,
                                    "originCurrency": token_in, "destinationCurrency": token_out,
                                    "amount": raw, "tradeType": "EXACT_INPUT"}, post=True)
        out = (((j or {}).get("details") or {}).get("currencyOut") or {}).get("amount")
        if out and int(out) > 0:
            return int(out), "Relay"
        j = await self._agg(LIFI, {"fromChain": 99901, "toChain": 99901, "fromToken": token_in,
                                   "toToken": token_out, "fromAmount": raw, "fromAddress": QUOTER})
        out = ((j or {}).get("estimate") or {}).get("toAmount")
        if out and int(out) > 0:
            return int(out), "LI.FI"
        return None

    async def round(self) -> dict | None:
        size, fee = self.size, MEXC_TAKER_PCT / 100.0
        book = await self._book()
        if not book:
            return None
        s: dict = {"ts": time.time(), "size": size, "bid": float(book["bids"][0][0]), "ask": float(book["asks"][0][0])}
        # DEX -> MEXC
        q = await self.quote(USDC_ELYSIUM, self.sp.token, str(int(size * 1e6)))
        if q and q[0] > 0:
            s["agg"] = q[1]
            qty = q[0] / 10 ** self.sp.decimals
            sold = walk(book["bids"], qty=qty)
            if sold:
                out = sold[1] * (1 - fee)
                s["dm"] = {"qty": qty, "buy": size / qty, "sell": sold[1] / qty, "worst": sold[2],
                           "out": out, "pct": (out / size - 1) * 100}
            else:
                s["dm"] = {"qty": qty, "buy": size / qty, "thin": True}
        # MEXC -> DEX
        bought = walk(book["asks"], usd=size) if "md" in self.sp.dirs else None
        if bought:
            qty = bought[0] * (1 - fee)
            q = await self.quote(self.sp.token, USDC_ELYSIUM, str(int(qty * 10 ** self.sp.decimals)))
            if q and q[0] > 0:
                s["agg"] = q[1]
                out = q[0] / 1e6
                s["md"] = {"qty": qty, "buy": size / bought[0], "worst": bought[2], "sell": out / qty,
                           "out": out, "pct": (out / size - 1) * 100}
        elif "md" in self.sp.dirs:
            s["md"] = {"thin": True}
        if not any("pct" in s.get(k, {}) for k in self.sp.dirs):
            if not any(s.get(k, {}).get("thin") for k in self.sp.dirs):
                return None
        self.snap = s
        await self._alerts(s)
        return s

    def best(self, s: dict | None = None) -> tuple[str, dict] | None:
        s = s or self.snap
        cands = [(k, s[k]) for k in self.sp.dirs if "pct" in s.get(k, {})]
        return max(cands, key=lambda kv: kv[1]["pct"]) if cands else None

    async def _alerts(self, s: dict) -> None:
        for kk in self.sp.dirs:
            if "pct" in s.get(kk, {}):
                self._conf[kk].add(s[kk]["pct"])
            else:
                self._conf[kk].reset()
        b, thr = self.best(s), self.threshold
        if not b or thr is None:
            return
        # a direction counts only if it held the level 3 quotes in a row
        held = {kk: c.low() for kk, c in self._conf.items() if c.low() is not None and "pct" in s.get(kk, {})}
        if not held:
            return
        k = max(held, key=held.get)
        d, hp = s[k], held[k]
        now = time.time()
        if hp >= thr and (self._alert_at is None or hp >= self._alert_at + ESCALATION_PCT):
            if now - self._alert_ts < PUSH_GAP_S and self._alert_at is not None:
                return
            self._alert_at, self._alert_ts = hp, now
            text = (f"🚨 <b>{self.sp.coin} {DIR_NAMES[k]} {d['pct']:+.2f}%</b>\n"
                    f"${s['size']:,.0f}: купівля {fp(d['buy'])} → продаж {fp(d['sell'])}, "
                    f"≈ ${d['out'] - s['size']:+,.2f} до комісій депу/виводу\n{self.status_line()}")
            await self.tg.send(text, self._buttons()["inline_keyboard"])
            if self.push is not None:
                url, title = (self.sp.kyber_buy, "Kyber купити") if k == "dm" else (self.sp.mexc_url, "MEXC купити")
                await self.push.send(f"{self.sp.coin} {DIR_NAMES[k]} {d['pct']:+.2f}%",
                                     f"${s['size']:,.0f}: {fp(d['buy'])} → {fp(d['sell'])}, "
                                     f"≈ ${d['out'] - s['size']:+,.2f}. {self.status_line()}",
                                     url=url, url_title=title)
            log.info("%s alert %+.2f%% (%s)", self.sp.key, d["pct"], k)
        elif self._alert_at is not None and hp < thr - CLEAR_MARGIN_PCT:
            self._alert_at = None

    def render(self) -> str:
        s = self.snap
        arrow = "⇄" if len(self.sp.dirs) > 1 else "→"
        lines = [f"{self.sp.icon} <b>{self.sp.coin}: Elysium ДЕКС {arrow} MEXC</b> · ${self.size:,.0f}"]
        if not s:
            lines.append("⏳ чекаю перше котирування")
        else:
            for k in self.sp.dirs:
                name = DIR_NAMES[k]
                d = s.get(k) or {}
                if d.get("thin"):
                    lines.append(f"⚪️ {name}: стакан MEXC затонкий на ${s['size']:,.0f}")
                elif "pct" in d:
                    mark = "🟢" if d["pct"] >= 1 else ("🟡" if d["pct"] > 0 else "🔴")
                    lines.append(f"{mark} {name} <b>{d['pct']:+.2f}%</b> (≈ ${d['out'] - s['size']:+,.2f}) · "
                                 f"{fp(d['buy'])} → {fp(d['sell'])}")
                else:
                    lines.append(f"⚪️ {name}: нема котирування")
            lines.append(f"MEXC бід {fp(s['bid'])} / аск {fp(s['ask'])} · тейкер MEXC {MEXC_TAKER_PCT:g}%, "
                         f"без комісій депу/виводу · ДЕКС: {s.get('agg', '-')}")
            age = time.time() - s["ts"]
            if age > STALE_S:
                lines.append(f"⚠️ котирування {age:.0f} с тому")
        lines.append(self.status_line())
        thr = self.threshold
        lines.append(f"🕐 {_now_local()} · " + (f"алерт від {thr:g}%" if thr is not None else "алерт вимкнено"))
        return "\n".join(lines)

    def _buttons(self) -> dict:
        row = [{"text": "KyberSwap купити", "url": self.sp.kyber_buy}]
        if "md" in self.sp.dirs:
            row.append({"text": "KyberSwap продати", "url": self.sp.kyber_sell})
        return {"inline_keyboard": [row, [{"text": f"MEXC {self.sp.coin}/USDT", "url": self.sp.mexc_url}]]}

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
                log.warning("%s pin edit failed (%s); will retry", self.sp.key, desc)
                return
        r = await self.tg.call("sendMessage", text=text, parse_mode="HTML", disable_web_page_preview=True,
                               disable_notification=True, reply_markup=self._buttons())
        if not r.get("ok"):
            log.warning("%s pin send failed: %s", self.sp.key, r.get("description"))
            return
        mid = r["result"]["message_id"]
        p = await self.tg.call("pinChatMessage", message_id=mid, disable_notification=True)
        if not p.get("ok"):
            log.warning("%s pin failed (bot needs 'Pin messages' right): %s", self.sp.key, p.get("description"))
        self.store.update(self.sp.key, message_id=mid)
        await self.store.save_settings()
        log.info("pinned %s spread message %s", self.sp.key, mid)

    async def pin_command(self, arg: str | None) -> bool:
        arg = (arg or "").strip().lower()
        if arg == "off":
            mid = self.rec.get("message_id")
            if mid:
                await self.tg.call("unpinChatMessage", message_id=mid)
            self.store.update(self.sp.key, on=False, message_id=None)
            await self.tg.send(f"{self.sp.icon} Закріплений спред {self.sp.coin} вимкнено.")
            return True
        if arg and arg != "on":
            raw = arg.replace(" ", "")
            size = float(raw[:-1]) * 1000 if raw.endswith("k") else float(raw)
            if not 20 <= size <= 100_000:
                await self.tg.send(f"Сума від $20 до $100k, напр. <code>/pin{self.sp.key} {self.sp.size:g}</code>")
                return False
            self.store.update(self.sp.key, size=size)
            self.snap = {}
        old = self.rec.get("message_id")
        if old and not arg:
            await self.tg.call("unpinChatMessage", message_id=old)
            self.store.update(self.sp.key, message_id=None)
        self.store.update(self.sp.key, on=True)
        if self.snap.get("size") != self.size:
            try:
                await self.round()
            except Exception as exc:  # noqa: BLE001
                log.warning("%s first quote failed: %s", self.sp.key, exc)
        await self._maybe_publish(force=True)
        return True

    async def command(self, arg: str | None, uid: str = "", name: str = "") -> bool:
        if arg is None:
            b, thr = self.best(), self.threshold
            head = (f"{self.sp.icon} {self.sp.coin} (${self.size:,.0f}): краще {DIR_NAMES[b[0]]} <b>{b[1]['pct']:+.2f}%</b>" if b
                    else f"{self.sp.icon} {self.sp.coin}: котирування ще нема")
            await self.tg.send(f"{head}\n{self.status_line()}\n"
                               + (f"Алерт у групу і Pushover від <b>{thr:g}%</b>\n" if thr is not None
                                  else "Алерт вимкнено\n")
                               + f"<code>/{self.sp.key} 20</code> — поріг алерту · <code>/{self.sp.key} off</code> — вимкнути · "
                               f"<code>/pin{self.sp.key} {self.sp.size:g}</code> — окремий закріп")
            return False
        if arg.lower() == "off":
            self.store.update(self.sp.key, alert_off=True)
            await self.tg.send(f"🔕 Алерт по спреду {self.sp.coin} вимкнено (статус депів MEXC і далі пишу).")
            return True
        pct = float(arg)
        if not 0.1 <= pct <= 500:
            await self.tg.send("Поріг від 0.1% до 500%.")
            return False
        self.store.update(self.sp.key, alert=pct, alert_off=False)
        self._alert_at = None
        arrow = "ДЕКС ⇄ MEXC в будь-який бік" if len(self.sp.dirs) > 1 else "ДЕКС → MEXC"
        await self.tg.send(f"{self.sp.icon} Алерт {self.sp.coin} {arrow} від <b>{pct:g}%</b>: повідомлення сюди і "
                           f"Pushover усім (далі на кожні +{ESCALATION_PCT:g}%, не частіше раз на 10 хв).")
        return True
