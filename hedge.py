"""Live PnL of an Elysium -> Aftermath KNTQ hedge, per person, as a web page served by the bot.

Each approved person gets their own link from /calc (sent to their private chat): their own
position, alerts and Pushover key. The position: KNTQ bought on Elysium (quantity + USDC
spent), the Aftermath short (quantity + average entry), where the KNTQ will be sold, extra
costs typed in by hand. Every ~8 s the bot prices closing it all right now:

    spot leg  = USDC from selling the KNTQ (Kyber HyperEVM, Kyber Elysium or HL spot bids) - USDC spent
    short leg = short qty * entry * (1 - taker) - cost of buying it back on Aftermath's asks * (1 + taker)
    PnL       = spot leg + short leg - extra costs

Aftermath funding: the API's estimatedFundingRate is per hour (the site shows it x8 as "8h");
negative means shorts pay. Cost per day for the short = -rate * 24 * short qty * mark.

Pushover, to the person's own key (set on the page, else their /pushover key in the bot):
    take profit  PnL holds >= X for 3 quotes; again every +$25
    stop loss    PnL holds <= -X for 3 quotes; again every -$25
    funding      the short pays >= $X a day at the current rate
at most once per 10 min per kind; each re-arms once the condition clears.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import time
from pathlib import Path

import httpx
from aiohttp import web

from after import AFTER_MARKET, AFTER_TAKER_PCT, AFTER_URL, walk_qty
from base import sell_into
from config import KNTQ_ELYSIUM, KNTQ_HYPEREVM, USDC_ELYSIUM, USDC_HYPEREVM
from confirm import Confirm

log = logging.getLogger("hedge")

CALC_RE = re.compile(r"^/calc(?:@\S+)?(?:\s+(new))?\s*$", re.I)
OWNER = "868931721"
POLL_S = 8.0
STEP_USD = 25.0
PUSH_GAP_S = 600.0
FUND_S = 60.0
AFTER_MARKETS = "https://aftermath.finance/api/perpetuals/markets"
VENUES = {"hyperevm": "Kyber HyperEVM", "elysium": "Kyber Elysium", "hl": "HL спот"}
PAGE = Path(__file__).with_name("hedge_page.html")
POS_FIELDS = ("spot_qty", "spot_cost", "short_qty", "short_entry")
OPT_FIELDS = ("extra", "tp_usd", "sl_usd", "fund_usd")
# What the owner had on 2026-12-01 04:40 (from his screenshots).
OWNER_START = {"spot_qty": 10521.4634, "spot_cost": 2715.0, "short_qty": 10520.99991, "short_entry": 0.27350,
               "venue": "hyperevm", "extra": 0.0}


def _num(v) -> float | None:
    if v in (None, ""):
        return None
    return float(str(v).replace(",", ".").replace(" ", ""))


class HedgeCalc:
    def __init__(self, cfg, markets, core, after, store, tg, push):
        self.cfg, self.markets, self.core, self.after = cfg, markets, core, after
        self.store, self.tg, self.push = store, tg, push
        self.live: dict[str, dict] = {}
        self.funding: dict = {}
        self._fund_at = 0.0
        self._conf: dict[str, Confirm] = {}
        self._runner: web.AppRunner | None = None
        self._migrate()

    # ---------- storage ----------

    @property
    def rec(self) -> dict:
        return self.store.get("hedge")

    def users(self) -> dict:
        return dict(self.rec.get("users") or {})

    def user(self, uid: str) -> dict:
        return dict(self.users().get(uid) or {})

    def save_user(self, uid: str, **kw) -> dict:
        users = self.users()
        u = {**(users.get(uid) or {}), **kw}
        users[uid] = u
        self.store.update("hedge", users=users)
        return u

    def _migrate(self) -> None:
        """v1.21 kept one key and one position at the top level: they become the owner's."""
        r = self.rec
        if "users" in r or not (r.get("key") or r.get("pos")):
            if OWNER not in self.users():
                self.save_user(OWNER, pos=dict(OWNER_START))
            return
        self.store.update("hedge", users={OWNER: {"key": r.get("key"), "pos": {**OWNER_START, **(r.get("pos") or {})}}},
                          key=None, pos=None, at=None, pushed=None)

    def key_for(self, uid: str, new: bool = False) -> str:
        u = self.user(uid)
        if new or not u.get("key"):
            u = self.save_user(uid, key=secrets.token_urlsafe(18))
        return u["key"]

    def uid_by_key(self, key: str) -> str | None:
        if not key:
            return None
        for uid, u in self.users().items():
            if u.get("key") and secrets.compare_digest(key, u["key"]):
                return uid
        return None

    # ---------- pricing ----------

    async def _spot_out(self, venue: str, qty: float) -> float | None:
        raw = str(int(qty * 1e18))
        if venue == "hl":
            sides = await self.core.sides()
            sold = sell_into(sides[0], qty) if sides else None
            return sold[0] * (1 - self.cfg.taker_fee_pct / 100.0) if sold else None
        if venue == "elysium":
            q = await self.markets.quote_elysium(KNTQ_ELYSIUM, USDC_ELYSIUM, raw, soft=True)
        else:
            q = await self.markets.quote_hyperevm(KNTQ_HYPEREVM, USDC_HYPEREVM, raw)
        return q[0] / 1e6 if q and q[0] > 0 else None

    async def _funding(self) -> None:
        if time.monotonic() - self._fund_at < FUND_S and self.funding:
            return
        self._fund_at = time.monotonic()
        try:
            r = await self.after.http.post(AFTER_MARKETS, json={"marketIds": [AFTER_MARKET]}, timeout=10)
            m = (r.json().get("marketDatas") or [{}])[0].get("market") or {}
            rate = float(m["estimatedFundingRate"])
            nxt = int(str(m.get("nextFundingTimestampMs", "0")).rstrip("n") or 0) / 1000
            self.funding = {"rate_h": rate, "next": nxt, "ts": time.time()}
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            log.warning("Aftermath funding read failed: %s", exc)

    async def price(self, pos: dict, ob: dict | None) -> dict | None:
        try:
            sq, cost, hq, entry = (float(pos[f]) for f in POS_FIELDS)
        except (KeyError, TypeError, ValueError):
            return None
        if min(sq, cost, hq, entry) <= 0:
            return None
        fee = AFTER_TAKER_PCT / 100.0
        venue = pos.get("venue") if pos.get("venue") in VENUES else "hyperevm"
        out: dict = {"ts": time.time(), "venue": VENUES[venue], "buy_px": cost / sq,
                     "entry_spread": (entry / (cost / sq) - 1) * 100, "mismatch": sq - hq}
        if ob:
            out.update(af_bid=float(ob["bids"][0]["price"]), af_ask=float(ob["asks"][0]["price"]))
            back = walk_qty(ob["asks"], hq)
            if back:
                close = back[0] * (1 + fee)
                out.update(close_cost=close, close_px=back[0] / hq, short_pnl=hq * entry * (1 - fee) - close)
            else:
                out["short_err"] = "аски Aftermath затонкі на весь шорт"
        else:
            out["short_err"] = "Aftermath не відповів"
        spot = await self._spot_out(venue, sq)
        if spot:
            out.update(spot_out=spot, spot_px=spot / sq, spot_pnl=spot - cost)
        else:
            out["spot_err"] = f"нема котирування ({VENUES[venue]})"
        if "spot_pnl" in out and "short_pnl" in out:
            pnl = out["spot_pnl"] + out["short_pnl"] - float(pos.get("extra") or 0)
            out.update(pnl=pnl, pnl_pct=pnl / cost * 100)
        f = self.funding
        if f:
            mark = (out["af_bid"] + out["af_ask"]) / 2 if out.get("af_bid") else entry
            per_day = -f["rate_h"] * 24 * hq * mark        # > 0: the short pays
            out.update(fund_8h_pct=f["rate_h"] * 8 * 100, fund_day_usd=per_day, fund_next=f["next"])
        return out

    # ---------- loop + alerts ----------

    async def run(self, stop: asyncio.Event) -> None:
        await self.serve()
        while not stop.is_set():
            try:
                await self.round()
            except Exception as exc:  # noqa: BLE001 - a bad round must not kill the loop
                log.warning("hedge round failed: %s", exc)
            try:
                await asyncio.wait_for(stop.wait(), timeout=POLL_S)
            except asyncio.TimeoutError:
                pass
        if self._runner:
            await self._runner.cleanup()

    async def round(self) -> None:
        users = {uid: u for uid, u in self.users().items() if u.get("pos")}
        if not users:
            return
        ob, _ = await asyncio.gather(self.after.book(), self._funding())
        for uid, u in users.items():
            live = await self.price(u["pos"], ob)
            if not live:
                continue
            old = self.live.get(uid) or {}
            if "spot_err" in live or "short_err" in live:   # keep the last good legs
                live = {**{k: v for k, v in old.items() if k not in live}, **live}
            self.live[uid] = live
            await self._alerts(uid, u, live)

    async def _send(self, uid: str, title: str, msg: str) -> bool:
        if self.push is None or not getattr(self.push, "app_token", None):
            return False
        key = self.user(uid).get("pushover") or self.push.users().get(uid)
        if not key:
            return False
        return await self.push._send_one(key, title, msg, self.push.priority, AFTER_URL, "Aftermath KNTQ")

    async def _alerts(self, uid: str, u: dict, live: dict) -> None:
        pos, st, now = u["pos"], dict(u.get("alerts") or {}), time.time()
        changed = False
        conf = self._conf.setdefault(uid, Confirm())
        if "pnl" in live:
            conf.add(live["pnl"])
        lo, hi = conf.low(), conf.high()

        def due(kind: str) -> bool:
            return now - float(st.get(kind + "_ts") or 0) >= PUSH_GAP_S

        tp = pos.get("tp_usd")
        if tp is not None and lo is not None:
            at = st.get("tp_at")
            if lo >= tp and (at is None or lo >= at + STEP_USD) and due("tp"):
                st.update(tp_at=round(lo, 2), tp_ts=now)
                changed = True
                await self._send(uid, f"✅ Хедж KNTQ: PnL {live['pnl']:+,.2f}$ ({live['pnl_pct']:+.2f}%)",
                                 f"Тейк від {tp:,.0f}$. Продаж {live['venue']} {live['spot_px']:.5f}, "
                                 f"відкуп шорта {live['close_px']:.5f}.")
            elif at is not None and lo < tp - 5:
                st["tp_at"] = None
                changed = True
        sl = pos.get("sl_usd")
        if sl is not None and hi is not None:
            lim, at = -abs(sl), st.get("sl_at")
            if hi <= lim and (at is None or hi <= at - STEP_USD) and due("sl"):
                st.update(sl_at=round(hi, 2), sl_ts=now)
                changed = True
                await self._send(uid, f"🛑 Хедж KNTQ: стоп, PnL {live['pnl']:+,.2f}$",
                                 f"Стоп −{abs(sl):,.0f}$. Продаж {live['venue']} {live['spot_px']:.5f}, "
                                 f"відкуп шорта {live['close_px']:.5f}.")
            elif at is not None and hi > lim + 5:
                st["sl_at"] = None
                changed = True
        fd, cost = pos.get("fund_usd"), live.get("fund_day_usd")
        if fd is not None and cost is not None:
            if cost >= fd and not st.get("fund_on") and due("fund"):
                st.update(fund_on=True, fund_ts=now)
                changed = True
                await self._send(uid, f"💸 Фандинг Aftermath: шорт платить ${cost:,.2f} на добу",
                                 f"Ставка {live['fund_8h_pct']:+.4f}% за 8 год, поріг ${fd:,.2f}/добу.")
            elif st.get("fund_on") and cost < fd * 0.8:
                st["fund_on"] = False
                changed = True
        if changed:
            self.save_user(uid, alerts=st)

    # ---------- web ----------

    def _who(self, request: web.Request) -> str | None:
        return self.uid_by_key(request.query.get("k", ""))

    async def serve(self) -> None:
        app = web.Application(client_max_size=16 * 1024)
        app.router.add_get("/", self._page)
        app.router.add_get("/api/state", self._state)
        app.router.add_post("/api/position", self._save)
        app.router.add_post("/api/testpush", self._testpush)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        port = int(os.environ.get("PORT", "8080"))
        await web.TCPSite(self._runner, "0.0.0.0", port).start()
        log.info("hedge calculator on :%d", port)

    async def _page(self, request: web.Request) -> web.Response:
        return web.Response(text=PAGE.read_text(encoding="utf-8"), content_type="text/html",
                            headers={"Cache-Control": "no-cache", "X-Frame-Options": "DENY",
                                     "Referrer-Policy": "no-referrer"})

    def _public(self, uid: str) -> dict:
        u = self.user(uid)
        own = u.get("pushover") or ""
        bot = self.push.users().get(uid) if self.push is not None else None
        return {"pos": u.get("pos") or {}, "live": self.live.get(uid) or {}, "name": u.get("name") or "",
                "pushover": ("свій ключ …" + own[-4:]) if own else ("ключ з бота" if bot else ""),
                "now": time.time()}

    async def _state(self, request: web.Request) -> web.Response:
        uid = self._who(request)
        if not uid:
            return web.json_response({"error": "bad key"}, status=403)
        return web.json_response(self._public(uid))

    async def _save(self, request: web.Request) -> web.Response:
        uid = self._who(request)
        if not uid:
            return web.json_response({"error": "bad key"}, status=403)
        try:
            b = await request.json()
            pos = {f: _num(b.get(f)) for f in POS_FIELDS}
            if any(v is None or v <= 0 for v in pos.values()):
                raise ValueError("position")
            pos["venue"] = b.get("venue") if b.get("venue") in VENUES else "hyperevm"
            for f in OPT_FIELDS:
                v = _num(b.get(f))
                pos[f] = (v or 0.0) if f == "extra" else (abs(v) if v is not None else None)
        except (ValueError, TypeError, json.JSONDecodeError):
            return web.json_response({"error": "перевір цифри: кількість, USDC і ціна мають бути більше 0"}, status=400)
        kw: dict = {"pos": pos, "alerts": {}}
        key = str(b.get("pushover_key") or "").strip()
        if key == "-":
            kw["pushover"] = None
        elif key:
            if not re.fullmatch(r"[A-Za-z0-9]{30}", key):
                return web.json_response({"error": "Pushover User Key це 30 латинських літер і цифр"}, status=400)
            if self.push is not None:
                ok, why = await self.push.validate(key)
                if not ok:
                    return web.json_response({"error": f"Pushover не прийняв ключ: {why}"}, status=400)
            kw["pushover"] = key
        self.save_user(uid, **kw)
        self._conf.pop(uid, None)
        await self.store.save_settings()
        ob = await self.after.book()
        await self._funding()
        live = await self.price(pos, ob)
        if live:
            self.live[uid] = live
        return web.json_response({"ok": True, **self._public(uid)})

    async def _testpush(self, request: web.Request) -> web.Response:
        uid = self._who(request)
        if not uid:
            return web.json_response({"error": "bad key"}, status=403)
        ok = await self._send(uid, "Хедж KNTQ: тест", "Pushover з калькулятора працює.")
        return web.json_response({"ok": bool(ok)})

    # ---------- /calc ----------

    async def command(self, uid: str, name: str, new: bool, private: bool = False) -> None:
        dom = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "").strip()
        if not dom:
            await self.tg.send("Калькулятор хеджа запущений, але в сервісу ще нема публічного домену Railway.")
            return
        key = self.key_for(uid, new)
        self.save_user(uid, name=name)
        await self.store.save_settings()
        # the link carries the key: it goes to the person's private chat, never to the group
        r = await self.tg.call("sendMessage", chat_id=uid, disable_web_page_preview=True, parse_mode="HTML",
                               text=f"🧮 Твій калькулятор хеджа Elysium → Aftermath:\n"
                                    f"https://{dom}/?k={key}\n"
                                    "Розрахунки і пуші тільки твої. Посилання нікому не кидай; "
                                    "<code>/calc new</code> — новий ключ, старе посилання перестане працювати.")
        if not r.get("ok"):
            log.warning("calc link to %s failed: %s", uid, r.get("description"))
        if private and r.get("ok"):
            return            # asked in the private chat: the link is the answer, the group hears nothing
        await self.tg.send(f"🧮 {name}, посилання на твій калькулятор скинув тобі в особисті." if r.get("ok") else
                           f"{name}, не можу написати тобі в особисті: відкрий бота в лс, натисни Start і знову /calc.")
