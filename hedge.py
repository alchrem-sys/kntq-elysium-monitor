"""Live PnL of an Elysium -> Aftermath KNTQ hedge, per person, as a web page served by the bot.

Anyone who writes /calc to the bot gets their own link (sent to their private chat): their
own position, alerts and Pushover key. Every field can be changed on the page at any time,
and a top-up (more KNTQ bought, more short opened) is folded into the averages. The position: KNTQ bought on Elysium (quantity + USDC
spent), the Aftermath short (quantity + average entry), where the KNTQ will be sold, extra
costs typed in by hand. Every ~8 s the bot prices closing it all right now:

    spot leg  = USDC from selling the KNTQ (Kyber HyperEVM, Kyber Elysium or HL spot bids) - USDC spent
    short leg = short qty * entry * (1 - taker) - cost of buying it back on Aftermath's asks * (1 + taker)
    PnL       = spot leg + short leg - funding already charged - extra costs

Funding goes into the PnL only once Aftermath has actually charged it: at every funding tick
(nextFundingTimestampMs passing) each short is charged -rate_h * short qty * mark, using the
last rate estimate seen before the tick. The projected cost per day is shown on its own and
never enters the PnL. The accrued sum is editable on the page (correct it, or 0 for a new
position).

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

CALC_RE = re.compile(r"^/calc(?:@\S+)?(?:\s+(new)|\s+\S+)?\s*$", re.I)
OWNER = "868931721"
POLL_S = 8.0
STEP_USD = 25.0
PUSH_GAP_S = 600.0
FUND_S = 60.0
AFTER_MARKETS = "https://aftermath.finance/api/perpetuals/markets"
VENUES = {"elysium": "Kyber Elysium", "hyperevm": "Kyber HyperEVM", "hl": "HL спот"}
DEFAULT_VENUE = "elysium"
MAX_USERS = 200
VIEW_S = 120.0       # a page polled within this long counts as open
QUOTE_OPEN_S = 10.0  # re-price an open page this often
QUOTE_ALERT_S = 30.0  # re-price a closed page that has alerts set this often (Kyber budget)
PAGE = Path(__file__).with_name("hedge_page.html")
POS_FIELDS = ("spot_qty", "spot_cost", "short_qty", "short_entry")
ALERT_FIELDS = ("tp_usd", "sl_usd", "fund_usd")
# What the owner had on 2026-12-01 04:40 (from his screenshots).
OWNER_START = {"spot_qty": 10521.4634, "spot_cost": 2715.0, "short_qty": 10520.99991, "short_entry": 0.27350,
               "venue": "hyperevm", "extra": 0.0}
# His position on 2026-12-03 01:35 (screenshots): 7 Elysium buys, Aftermath short averaged.
OWNER_1203 = {"spot_qty": 11243.923931, "spot_cost": 2510.0, "short_qty": 11249.99996, "short_entry": 0.23861,
              "venue": "elysium", "extra": 0.0}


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
        self._seen: dict[str, float] = {}
        self._quoted: dict[str, float] = {}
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
        """v1.21 kept one key and one position at the top level: they become the owner's.
        2026-12-03, once: the owner's position becomes the one he has now."""
        r = self.rec
        if "users" in r or not (r.get("key") or r.get("pos")):
            if OWNER not in self.users():
                self.save_user(OWNER, pos=dict(OWNER_START))
        else:
            self.store.update("hedge", users={OWNER: {"key": r.get("key"),
                                                      "pos": {**OWNER_START, **(r.get("pos") or {})}}},
                              key=None, pos=None, at=None, pushed=None)
        if not self.rec.get("owner_1203"):
            old = self.user(OWNER).get("pos") or {}
            self.save_user(OWNER, pos={**OWNER_1203, **{f: old.get(f) for f in ALERT_FIELDS}}, alerts={})
            self.store.update("hedge", owner_1203=True)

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
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            log.warning("Aftermath funding read failed: %s", exc)
            return
        prev = self.rec.get("fund_seen") or {}
        tick = float(prev.get("next") or 0)
        if tick and time.time() >= tick and tick > float(self.rec.get("fund_tick") or 0):
            await self._accrue(tick, float(prev["rate_h"]))
        self.funding = {"rate_h": rate, "next": nxt, "ts": time.time()}
        self.store.update("hedge", fund_seen={"rate_h": rate, "next": nxt})

    async def _accrue(self, tick: float, rate_h: float) -> None:
        """A funding tick has passed: charge every open short what Aftermath just took."""
        ob = await self.after.book()
        mid = (float(ob["bids"][0]["price"]) + float(ob["asks"][0]["price"])) / 2 if ob else None
        n = 0
        for uid, u in self.users().items():
            pos = dict(u.get("pos") or {})
            try:
                hq, entry = float(pos["short_qty"]), float(pos["short_entry"])
            except (KeyError, TypeError, ValueError):
                continue
            if hq <= 0 or float(pos.get("fund_since") or 0) > tick:
                continue
            paid = -rate_h * hq * (mid or entry)         # > 0: the short paid
            pos["fund_paid"] = round(float(pos.get("fund_paid") or 0) + paid, 6)
            pos["fund_n"] = int(pos.get("fund_n") or 0) + 1
            self.save_user(uid, pos=pos)
            n += 1
        self.store.update("hedge", fund_tick=tick)
        await self.store.save_settings()
        log.info("funding tick %s: rate %+.6f%%/h charged to %d short(s)",
                 time.strftime("%H:%M", time.gmtime(tick)), rate_h * 100, n)

    async def price(self, pos: dict, ob: dict | None) -> dict | None:
        try:
            sq, cost, hq, entry = (float(pos[f]) for f in POS_FIELDS)
        except (KeyError, TypeError, ValueError):
            return None
        if min(sq, cost, hq, entry) <= 0:
            return None
        fee = AFTER_TAKER_PCT / 100.0
        venue = pos.get("venue") if pos.get("venue") in VENUES else DEFAULT_VENUE
        out: dict = {"ts": time.time(), "venue": VENUES[venue], "buy_px": cost / sq,
                     "fund_paid": float(pos.get("fund_paid") or 0), "fund_n": int(pos.get("fund_n") or 0),
                     "entry_spread": (entry / (cost / sq) - 1) * 100, "mismatch": sq - hq}
        if ob:
            out.update(af_bid=float(ob["bids"][0]["price"]), af_ask=float(ob["asks"][0]["price"]))
            if ob.get("asks_age"):
                out["book_note"] = (f"ММ на Aftermath розсунув лімітки: закриття по останньому нормальному "
                                    f"стакану {ob['asks_age'] / 60:.0f} хв тому")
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
            paid = float(pos.get("fund_paid") or 0)
            pnl = out["spot_pnl"] + out["short_pnl"] - paid - float(pos.get("extra") or 0)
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
                await self._funding()          # every 60 s regardless, so no tick is missed
                await self.round()
            except Exception as exc:  # noqa: BLE001 - a bad round must not kill the loop
                log.warning("hedge round failed: %s", exc)
            try:
                await asyncio.wait_for(stop.wait(), timeout=POLL_S)
            except asyncio.TimeoutError:
                pass
        if self._runner:
            await self._runner.cleanup()

    def _due(self, uid: str, u: dict, now: float) -> bool:
        """Who gets priced this round. Each Kyber quote counts against one shared rate limit,
        so a closed page with no alerts is not priced at all."""
        pos = u.get("pos") or {}
        if any(pos.get(f) in (None, "") for f in POS_FIELDS):
            return False
        open_ = now - self._seen.get(uid, -1e9) < VIEW_S
        alerts = any(pos.get(f) is not None for f in ALERT_FIELDS)
        if not open_ and not alerts:
            return False
        gap = QUOTE_OPEN_S if open_ else QUOTE_ALERT_S
        return now - self._quoted.get(uid, -1e9) >= gap

    async def round(self) -> None:
        now = time.monotonic()
        users = {uid: u for uid, u in self.users().items() if self._due(uid, u, now)}
        if not users:
            return
        ob, _ = await asyncio.gather(self.after.book(), self._funding())
        for uid, u in users.items():
            self._quoted[uid] = time.monotonic()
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
        uid = self.uid_by_key(request.query.get("k", ""))
        if uid:
            self._seen[uid] = time.monotonic()
        return uid

    async def serve(self) -> None:
        app = web.Application(client_max_size=16 * 1024)
        app.router.add_get("/", self._page)
        app.router.add_get("/api/state", self._state)
        app.router.add_post("/api/position", self._save)
        app.router.add_post("/api/add", self._add)
        app.router.add_post("/api/alerts", self._alerts_save)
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

    @staticmethod
    def _err(text: str) -> web.Response:
        return web.json_response({"error": text}, status=400)

    async def _reprice(self, uid: str) -> None:
        pos = self.user(uid).get("pos") or {}
        self._conf.pop(uid, None)
        ob = await self.after.book()
        await self._funding()
        live = await self.price(pos, ob)
        if live:
            self.live[uid] = live
            self._quoted[uid] = time.monotonic()
        else:
            self.live.pop(uid, None)

    async def _save(self, request: web.Request) -> web.Response:
        """The position card: any field can be changed at any time; alerts are kept."""
        uid = self._who(request)
        if not uid:
            return web.json_response({"error": "bad key"}, status=403)
        try:
            b = await request.json()
            new = {f: _num(b.get(f)) for f in POS_FIELDS}
            if any(v is None or v <= 0 for v in new.values()):
                raise ValueError("position")
            new["extra"] = _num(b.get("extra")) or 0.0
            fp = _num(b.get("fund_paid")) if "fund_paid" in b else None
        except (ValueError, TypeError, json.JSONDecodeError):
            return self._err("перевір цифри: кількість, USDC і ціна мають бути більше 0")
        new["venue"] = b.get("venue") if b.get("venue") in VENUES else DEFAULT_VENUE
        old = self.user(uid).get("pos") or {}
        if any(old.get(f) in (None, "") for f in POS_FIELDS):      # a new position: funding from now
            new.update(fund_since=time.time(), fund_paid=0.0, fund_n=0)
        if "fund_paid" in b:
            new["fund_paid"] = fp or 0.0
            if not fp:
                new.update(fund_n=0, fund_since=time.time())
        self.save_user(uid, pos={**old, **new}, alerts={})
        await self.store.save_settings()
        await self._reprice(uid)
        return web.json_response({"ok": True, **self._public(uid)})

    async def _add(self, request: web.Request) -> web.Response:
        """A top-up: KNTQ bought for USDC and/or more short at a price, folded into the averages."""
        uid = self._who(request)
        if not uid:
            return web.json_response({"error": "bad key"}, status=403)
        pos = dict(self.user(uid).get("pos") or {})
        if any(pos.get(f) in (None, "") for f in POS_FIELDS):
            return self._err("спершу збережи позицію, тоді додавай долив")
        try:
            b = await request.json()
            aq, ac, sq, sp = (_num(b.get(f)) for f in ("add_qty", "add_cost", "add_short", "add_px"))
        except (ValueError, TypeError, json.JSONDecodeError):
            return self._err("перевір цифри доливу")
        spot, short = (aq, ac) != (None, None), (sq, sp) != (None, None)
        if not spot and not short:
            return self._err("впиши докупку (KNTQ і USDC) або шорт (KNTQ і ціну)")
        if spot and not (aq and ac and aq > 0 and ac > 0):
            return self._err("докупка: потрібні і KNTQ, і USDC, більше 0")
        if short and not (sq and sp and sq > 0 and sp > 0):
            return self._err("шорт: потрібні і кількість, і ціна входу, більше 0")
        if spot:
            pos["spot_qty"] = round(float(pos["spot_qty"]) + aq, 8)
            pos["spot_cost"] = round(float(pos["spot_cost"]) + ac, 6)
        if short:
            q0, e0 = float(pos["short_qty"]), float(pos["short_entry"])
            pos["short_qty"] = round(q0 + sq, 8)
            pos["short_entry"] = round((q0 * e0 + sq * sp) / (q0 + sq), 8)
        self.save_user(uid, pos=pos, alerts={})
        await self.store.save_settings()
        await self._reprice(uid)
        return web.json_response({"ok": True, **self._public(uid)})

    async def _alerts_save(self, request: web.Request) -> web.Response:
        """The Pushover card: key and thresholds, no position needed."""
        uid = self._who(request)
        if not uid:
            return web.json_response({"error": "bad key"}, status=403)
        try:
            b = await request.json()
            th = {f: _num(b.get(f)) for f in ALERT_FIELDS}
        except (ValueError, TypeError, json.JSONDecodeError):
            return self._err("перевір цифри пушів")
        th = {f: (abs(v) if v else None) for f, v in th.items()}
        kw: dict = {}
        key = str(b.get("pushover_key") or "").strip()
        if key == "-":
            kw["pushover"] = None
        elif key:
            if not re.fullmatch(r"[A-Za-z0-9]{30}", key):
                return self._err("Pushover User Key це 30 латинських літер і цифр")
            if self.push is not None:
                ok, why = await self.push.validate(key)
                if not ok:
                    return self._err(f"Pushover не прийняв ключ: {why}")
            kw["pushover"] = key
        pos = {**(self.user(uid).get("pos") or {}), **th}
        self.save_user(uid, pos=pos, alerts={}, **kw)
        self._conf.pop(uid, None)
        await self.store.save_settings()
        return web.json_response({"ok": True, **self._public(uid)})

    async def _testpush(self, request: web.Request) -> web.Response:
        uid = self._who(request)
        if not uid:
            return web.json_response({"error": "bad key"}, status=403)
        ok = await self._send(uid, "Хедж KNTQ: тест", "Pushover з калькулятора працює.")
        return web.json_response({"ok": bool(ok)})

    # ---------- /calc ----------

    async def command(self, uid: str, name: str, new: bool, private: bool = False) -> None:
        """/calc works in the private chat with the bot only; the link goes back there and the
        group (and its topic) never hears about it. /calc in the group is ignored."""
        if not private:
            log.info("/calc from %s in the group: ignored (private chat only)", uid)
            return
        dom = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "").strip()
        if not dom:
            await self.tg.call("sendMessage", chat_id=uid, text="Калькулятор тимчасово без адреси, спробуй пізніше.")
            log.warning("/calc: no RAILWAY_PUBLIC_DOMAIN")
            return
        if uid not in self.users() and len(self.users()) >= MAX_USERS:
            await self.tg.call("sendMessage", chat_id=uid, text="Калькулятор зараз заповнений, напиши власнику бота.")
            return
        key = self.key_for(uid, new)
        self.save_user(uid, name=name)
        await self.store.save_settings()
        r = await self.tg.call("sendMessage", chat_id=uid, disable_web_page_preview=True, parse_mode="HTML",
                               text=f"🧮 Твій калькулятор хеджа Elysium → Aftermath:\n"
                                    f"https://{dom}/?k={key}\n"
                                    "Розрахунки і пуші тільки твої, всі цифри можна міняти на сайті. "
                                    "Посилання нікому не кидай; "
                                    "<code>/calc new</code> — новий ключ, старе посилання перестане працювати.")
        if not r.get("ok"):
            log.warning("calc link to %s failed: %s", uid, r.get("description"))
