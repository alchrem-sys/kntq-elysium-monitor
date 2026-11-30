"""MONTRA spread Elysium DEX <-> MEXC spot: tracking only, its own pinned message.

Both directions for the same dollar size:
    DEX -> MEXC: buy MONTRA with USDC on Elysium (KyberSwap), sell into MEXC bids
    MEXC -> DEX: buy MONTRA from MEXC asks with USDT, sell on Elysium (KyberSwap)

    spread% = dollars out (minus MEXC taker fee) / dollars in - 1

Deposit/withdrawal fees and gas do not scale with size and are not included.

Alert: when either direction reaches the threshold (default 20%) the group gets a
message with buttons and everyone with a /pushover key gets a push; again on every
further +5%, at most once per 10 min, re-armed once it falls 2% below the threshold.

MEXC deposit/withdrawal status for MONTRA comes from /api/v3/capital/config/getall,
which needs a key (MEXC_API_KEY / MEXC_API_SECRET, read-only is enough). A change of
either flag on any network goes to the group and to Pushover.

/pinmontra 500  separate pinned message for a $500 lap (/pinmontra off)
/montra 20      alert threshold in %; /montra off disables; /montra shows the state
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import re
import time
from urllib.parse import urlencode

import httpx

from confirm import Confirm
from pin import _now_local

log = logging.getLogger("montra")

MONTRA_RE = re.compile(r"^/montra(?:@\S+)?(?:\s+(off|[0-9]*\.?[0-9]+))?\s*%?\s*$", re.I)
PINMONTRA_RE = re.compile(r"^/pinmontra(?:@\S+)?(?:\s+(off|on|[0-9]*\.?[0-9]+\s*[kK]?))?\s*$", re.I)

MONTRA_ELYSIUM = "0x063f7cc5339f92a5fd7baf3d22233044fda1f327"   # symbol() MONTRA, 18 decimals
USDC_ELYSIUM = "0xb47c4C8F73F009CC0C0d3f92B388d13E293F0B65"
MEXC_DEPTH = "https://api.mexc.com/api/v3/depth"
MEXC_CONFIG = "https://api.mexc.com/api/v3/capital/config/getall"
MEXC_COIN = "MONTRA"
STATUS_S = 60.0
MEXC_SYMBOL = "MONTRAUSDT"
MEXC_URL = "https://www.mexc.com/exchange/MONTRA_USDT"
KYBER_BUY_URL = f"https://kyberswap.com/swap/elysium?inputCurrency={USDC_ELYSIUM}&outputCurrency={MONTRA_ELYSIUM}"
KYBER_SELL_URL = f"https://kyberswap.com/swap/elysium?inputCurrency={MONTRA_ELYSIUM}&outputCurrency={USDC_ELYSIUM}"
MEXC_TAKER_PCT = 0.05
DEFAULT_SIZE = 500.0
POLL_S = 4.0
ALERT_ONLY_POLL_S = 10.0   # no pin: alert-only pace, leaves Kyber room for KNTQ/HYPE
MAX_PAUSE_S = 30.0
EDIT_S = 15.0
FORCE_EDIT_S = 60.0
STALE_S = 60.0
DEFAULT_ALERT_PCT = 20.0
ESCALATION_PCT = 5.0
CLEAR_MARGIN_PCT = 2.0
PUSH_GAP_S = 600.0
DIRS = {"dm": "ДЕКС → MEXC", "md": "MEXC → ДЕКС"}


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


class MontraScan:
    def __init__(self, cfg, markets, http: httpx.AsyncClient, store, tg, pushover=None):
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
        self._conf = {k: Confirm() for k in DIRS}
        self._alert_ts = 0.0

    @property
    def rec(self) -> dict:
        return self.store.get("montra")

    @property
    def size(self) -> float:
        return float(self.rec.get("size") or DEFAULT_SIZE)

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
                    log.warning("montra status failed: %s", exc)
            if self.active:
                try:
                    s = await self.round()
                    self._pause = max(POLL_S, self._pause * 0.85) if s else min(MAX_PAUSE_S, self._pause * 2)
                    wait = self._pause if self.rec.get("on") else max(self._pause, ALERT_ONLY_POLL_S)
                    if self.rec.get("on"):
                        await self._maybe_publish()
                except Exception as exc:  # noqa: BLE001 - a bad round must not kill the loop
                    log.warning("montra round failed: %s", exc)
                    wait = MAX_PAUSE_S
            try:
                await asyncio.wait_for(stop.wait(), timeout=wait)
            except asyncio.TimeoutError:
                pass

    async def _book(self) -> dict | None:
        try:
            r = await self.http.get(MEXC_DEPTH, params={"symbol": MEXC_SYMBOL, "limit": 100}, timeout=10)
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
        coin = next((c for c in coins if str(c.get("coin", "")).upper() == MEXC_COIN), None)
        if coin is None:
            self.nets_err = "MONTRA нема в списку монет MEXC"
            return
        nets = {}
        for n in coin.get("networkList") or []:
            name = n.get("netWork") or n.get("network") or n.get("name") or "?"
            nets[name] = {"dep": bool(n.get("depositEnable")), "wd": bool(n.get("withdrawEnable"))}
        old = self.nets if self.nets is not None else self.rec.get("nets")
        self.nets = nets
        if old is None:
            self.store.update("montra", nets=nets)
            log.info("montra MEXC status first read: %s", nets)
            return
        changes = []
        for name, now in nets.items():
            was = old.get(name) or {}
            for k, label in (("dep", "депозит"), ("wd", "вивід")):
                if was.get(k) is not None and was.get(k) != now[k]:
                    changes.append(f"{'✅' if now[k] else '⛔️'} {label} MONTRA ({name}) "
                                   f"{'ВІДКРИЛИ' if now[k] else 'ЗАКРИЛИ'}")
        if changes or nets != old:
            self.store.update("montra", nets=nets)
            await self.store.save_settings()
        if changes:
            body = "\n".join(changes)
            log.info("montra MEXC status change: %s", body)
            await self.tg.send(f"🟣 <b>MEXC MONTRA</b>\n{body}", self._buttons()["inline_keyboard"])
            if self.push is not None:
                await self.push.send("MEXC MONTRA: " + changes[0].split(" ", 1)[1],
                                     body, url=MEXC_URL, url_title="MEXC MONTRA/USDT")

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

    async def round(self) -> dict | None:
        size, fee = self.size, MEXC_TAKER_PCT / 100.0
        book = await self._book()
        if not book:
            return None
        s: dict = {"ts": time.time(), "size": size, "bid": float(book["bids"][0][0]), "ask": float(book["asks"][0][0])}
        # DEX -> MEXC
        q = await self.markets.quote_elysium(USDC_ELYSIUM, MONTRA_ELYSIUM, str(int(size * 1e6)), soft=True)
        if q and q[0] > 0:
            qty = q[0] / 1e18
            sold = walk(book["bids"], qty=qty)
            if sold:
                out = sold[1] * (1 - fee)
                s["dm"] = {"qty": qty, "buy": size / qty, "sell": sold[1] / qty, "worst": sold[2],
                           "out": out, "pct": (out / size - 1) * 100}
            else:
                s["dm"] = {"qty": qty, "buy": size / qty, "thin": True}
        # MEXC -> DEX
        bought = walk(book["asks"], usd=size)
        if bought:
            qty = bought[0] * (1 - fee)
            q = await self.markets.quote_elysium(MONTRA_ELYSIUM, USDC_ELYSIUM, str(int(qty * 1e18)), soft=True)
            if q and q[0] > 0:
                out = q[0] / 1e6
                s["md"] = {"qty": qty, "buy": size / bought[0], "worst": bought[2], "sell": out / qty,
                           "out": out, "pct": (out / size - 1) * 100}
        else:
            s["md"] = {"thin": True}
        if "pct" not in s.get("dm", {}) and "pct" not in s.get("md", {}):
            if not (s.get("dm", {}).get("thin") or s.get("md", {}).get("thin")):
                return None
        self.snap = s
        await self._alerts(s)
        return s

    def best(self, s: dict | None = None) -> tuple[str, dict] | None:
        s = s or self.snap
        cands = [(k, s[k]) for k in DIRS if "pct" in s.get(k, {})]
        return max(cands, key=lambda kv: kv[1]["pct"]) if cands else None

    async def _alerts(self, s: dict) -> None:
        for kk in DIRS:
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
            text = (f"🚨 <b>MONTRA {DIRS[k]} {d['pct']:+.2f}%</b>\n"
                    f"${s['size']:,.0f}: купівля {d['buy']:.5f} → продаж {d['sell']:.5f}, "
                    f"≈ ${d['out'] - s['size']:+,.2f} до комісій депу/виводу\n{self.status_line()}")
            await self.tg.send(text, self._buttons()["inline_keyboard"])
            if self.push is not None:
                url, title = (KYBER_BUY_URL, "Kyber купити") if k == "dm" else (MEXC_URL, "MEXC купити")
                await self.push.send(f"MONTRA {DIRS[k]} {d['pct']:+.2f}%",
                                     f"${s['size']:,.0f}: {d['buy']:.5f} → {d['sell']:.5f}, "
                                     f"≈ ${d['out'] - s['size']:+,.2f}. {self.status_line()}",
                                     url=url, url_title=title)
            log.info("montra alert %+.2f%% (%s)", d["pct"], k)
        elif self._alert_at is not None and hp < thr - CLEAR_MARGIN_PCT:
            self._alert_at = None

    def render(self) -> str:
        s = self.snap
        lines = [f"🟣 <b>MONTRA: Elysium ДЕКС ⇄ MEXC</b> · ${self.size:,.0f}"]
        if not s:
            lines.append("⏳ чекаю перше котирування")
        else:
            for k, name in DIRS.items():
                d = s.get(k) or {}
                if d.get("thin"):
                    lines.append(f"⚪️ {name}: стакан MEXC затонкий на ${s['size']:,.0f}")
                elif "pct" in d:
                    mark = "🟢" if d["pct"] >= 1 else ("🟡" if d["pct"] > 0 else "🔴")
                    lines.append(f"{mark} {name} <b>{d['pct']:+.2f}%</b> (≈ ${d['out'] - s['size']:+,.2f}) · "
                                 f"{d['buy']:.5f} → {d['sell']:.5f}")
                else:
                    lines.append(f"⚪️ {name}: нема котирування")
            lines.append(f"MEXC бід {s['bid']:.5f} / аск {s['ask']:.5f} · тейкер MEXC {MEXC_TAKER_PCT:g}%, "
                         "без комісій депу/виводу")
            age = time.time() - s["ts"]
            if age > STALE_S:
                lines.append(f"⚠️ котирування {age:.0f} с тому")
        lines.append(self.status_line())
        thr = self.threshold
        lines.append(f"🕐 {_now_local()} · " + (f"алерт від {thr:g}%" if thr is not None else "алерт вимкнено"))
        return "\n".join(lines)

    def _buttons(self) -> dict:
        return {"inline_keyboard": [[{"text": "KyberSwap купити", "url": KYBER_BUY_URL},
                                     {"text": "KyberSwap продати", "url": KYBER_SELL_URL}],
                                    [{"text": "MEXC MONTRA/USDT", "url": MEXC_URL}]]}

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
                log.warning("montra pin edit failed (%s); will retry", desc)
                return
        r = await self.tg.call("sendMessage", text=text, parse_mode="HTML", disable_web_page_preview=True,
                               disable_notification=True, reply_markup=self._buttons())
        if not r.get("ok"):
            log.warning("montra pin send failed: %s", r.get("description"))
            return
        mid = r["result"]["message_id"]
        p = await self.tg.call("pinChatMessage", message_id=mid, disable_notification=True)
        if not p.get("ok"):
            log.warning("montra pin failed (bot needs 'Pin messages' right): %s", p.get("description"))
        self.store.update("montra", message_id=mid)
        await self.store.save_settings()
        log.info("pinned montra spread message %s", mid)

    async def pin_command(self, arg: str | None) -> bool:
        arg = (arg or "").strip().lower()
        if arg == "off":
            mid = self.rec.get("message_id")
            if mid:
                await self.tg.call("unpinChatMessage", message_id=mid)
            self.store.update("montra", on=False, message_id=None)
            await self.tg.send("🟣 Закріплений спред MONTRA вимкнено.")
            return True
        if arg and arg != "on":
            raw = arg.replace(" ", "")
            size = float(raw[:-1]) * 1000 if raw.endswith("k") else float(raw)
            if not 20 <= size <= 100_000:
                await self.tg.send("Сума від $20 до $100k, напр. <code>/pinmontra 500</code>")
                return False
            self.store.update("montra", size=size)
            self.snap = {}
        old = self.rec.get("message_id")
        if old and not arg:
            await self.tg.call("unpinChatMessage", message_id=old)
            self.store.update("montra", message_id=None)
        self.store.update("montra", on=True)
        if self.snap.get("size") != self.size:
            try:
                await self.round()
            except Exception as exc:  # noqa: BLE001
                log.warning("montra first quote failed: %s", exc)
        await self._maybe_publish(force=True)
        return True

    async def command(self, arg: str | None, uid: str = "", name: str = "") -> bool:
        if arg is None:
            b, thr = self.best(), self.threshold
            head = (f"🟣 MONTRA (${self.size:,.0f}): краще {DIRS[b[0]]} <b>{b[1]['pct']:+.2f}%</b>" if b
                    else "🟣 MONTRA: котирування ще нема")
            await self.tg.send(f"{head}\n{self.status_line()}\n"
                               + (f"Алерт у групу і Pushover від <b>{thr:g}%</b>\n" if thr is not None
                                  else "Алерт вимкнено\n")
                               + "<code>/montra 20</code> — поріг алерту · <code>/montra off</code> — вимкнути · "
                               "<code>/pinmontra 500</code> — окремий закріп")
            return False
        if arg.lower() == "off":
            self.store.update("montra", alert_off=True)
            await self.tg.send("🔕 Алерт по спреду MONTRA вимкнено (статус депів MEXC і далі пишу).")
            return True
        pct = float(arg)
        if not 0.1 <= pct <= 500:
            await self.tg.send("Поріг від 0.1% до 500%.")
            return False
        self.store.update("montra", alert=pct, alert_off=False)
        self._alert_at = None
        await self.tg.send(f"🟣 Алерт MONTRA ДЕКС ⇄ MEXC від <b>{pct:g}%</b> в будь-який бік: повідомлення сюди і "
                           f"Pushover усім (далі на кожні +{ESCALATION_PCT:g}%, не частіше раз на 10 хв).")
        return True
