"""Live PnL of the Elysium -> Aftermath hedge, as a web page served by the bot.

The position (entered on the page): KNTQ bought on Elysium (quantity + USDC spent), the
Aftermath short (quantity + average entry), where the KNTQ will be sold, and extra costs.
Every ~8 s the bot prices closing it all right now:

    spot leg  = USDC from selling the KNTQ (Kyber HyperEVM, Kyber Elysium or HL spot bids) - USDC spent
    short leg = short qty * entry * (1 - taker) - cost of buying it back on Aftermath's asks * (1 + taker)
    PnL       = spot leg + short leg - extra costs (funding, gas, bridge: typed in by hand)

Pushover: when the PnL holds at or above the alert for 3 quotes in a row, the owner's phone
gets a push (again on every further +$25, at most once per 10 min).

The page is public on the bot's Railway domain, but everything behind /api needs the key
from /calc (kept in Redis, never logged). /calc new makes a new key.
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

from aiohttp import web

from after import AFTER_TAKER_PCT, AFTER_URL, walk_qty
from base import sell_into
from config import KNTQ_ELYSIUM, KNTQ_HYPEREVM, USDC_ELYSIUM, USDC_HYPEREVM
from confirm import Confirm

log = logging.getLogger("hedge")

CALC_RE = re.compile(r"^/calc(?:@\S+)?(?:\s+(new))?\s*$", re.I)
OWNER = "868931721"
POLL_S = 8.0
ESCALATION_USD = 25.0
PUSH_GAP_S = 600.0
VENUES = {"hyperevm": "Kyber HyperEVM", "elysium": "Kyber Elysium", "hl": "HL спот"}
PAGE = Path(__file__).with_name("hedge_page.html")
# What the owner had on 2026-12-01 04:40 (from his screenshots): used until he saves his own.
START = {"spot_qty": 10521.4634, "spot_cost": 2715.0, "short_qty": 10520.99991, "short_entry": 0.27350,
         "venue": "hyperevm", "extra": 0.0, "alert_usd": None}


class HedgeCalc:
    def __init__(self, cfg, markets, core, after, store, tg, push):
        self.cfg, self.markets, self.core, self.after = cfg, markets, core, after
        self.store, self.tg, self.push = store, tg, push
        self.live: dict = {}
        self._conf = Confirm()
        self._runner: web.AppRunner | None = None

    @property
    def rec(self) -> dict:
        return self.store.get("hedge")

    @property
    def pos(self) -> dict:
        return {**START, **(self.rec.get("pos") or {})}

    def key(self) -> str:
        k = self.rec.get("key")
        if not k:
            k = secrets.token_urlsafe(18)
            self.store.update("hedge", key=k)
        return k

    # ---------- pricing ----------

    async def _spot_out(self, venue: str, qty: float) -> tuple[float, str] | None:
        raw = str(int(qty * 1e18))
        if venue == "hl":
            sides = await self.core.sides()
            sold = sell_into(sides[0], qty) if sides else None
            return (sold[0] * (1 - self.cfg.taker_fee_pct / 100.0), "HL біди") if sold else None
        if venue == "elysium":
            q = await self.markets.quote_elysium(KNTQ_ELYSIUM, USDC_ELYSIUM, raw, soft=True)
        else:
            q = await self.markets.quote_hyperevm(KNTQ_HYPEREVM, USDC_HYPEREVM, raw)
        return (q[0] / 1e6, "Kyber") if q and q[0] > 0 else None

    async def price(self) -> dict | None:
        p = self.pos
        sq, cost, hq, entry = float(p["spot_qty"]), float(p["spot_cost"]), float(p["short_qty"]), float(p["short_entry"])
        if sq <= 0 or hq <= 0 or entry <= 0:
            return None
        fee = AFTER_TAKER_PCT / 100.0
        ob, spot = await asyncio.gather(self.after.book(), self._spot_out(p["venue"], sq))
        out: dict = {"ts": time.time(), "venue": VENUES.get(p["venue"], p["venue"])}
        if ob:
            out.update(af_bid=float(ob["bids"][0]["price"]), af_ask=float(ob["asks"][0]["price"]))
            back = walk_qty(ob["asks"], hq)
            if back:
                close = back[0] * (1 + fee)
                out.update(close_cost=close, close_px=back[0] / hq, close_worst=back[1],
                           short_pnl=hq * entry * (1 - fee) - close)
            else:
                out["short_err"] = "аски Aftermath затонкі на весь шорт"
        else:
            out["short_err"] = "Aftermath не відповів"
        if spot:
            out.update(spot_out=spot[0], spot_px=spot[0] / sq, spot_pnl=spot[0] - cost)
        else:
            out["spot_err"] = f"нема котирування ({out['venue']})"
        if "spot_pnl" in out and "short_pnl" in out:
            pnl = out["spot_pnl"] + out["short_pnl"] - float(p.get("extra") or 0)
            out.update(pnl=pnl, pnl_pct=pnl / cost * 100 if cost else 0.0)
        out.update(entry_spread=(entry / (cost / sq) - 1) * 100 if cost else None,
                   buy_px=cost / sq, mismatch=sq - hq)
        return out

    # ---------- loop + alert ----------

    async def run(self, stop: asyncio.Event) -> None:
        await self.serve()
        while not stop.is_set():
            try:
                live = await self.price()
                if live:
                    keep = {k: v for k, v in self.live.items() if k not in live and k.endswith(("_pnl", "_out", "_px", "_cost"))}
                    self.live = {**keep, **live} if ("spot_err" in live or "short_err" in live) else live
                    await self._alert(live)
            except Exception as exc:  # noqa: BLE001 - a bad round must not kill the loop
                log.warning("hedge round failed: %s", exc)
            try:
                await asyncio.wait_for(stop.wait(), timeout=POLL_S)
            except asyncio.TimeoutError:
                pass
        if self._runner:
            await self._runner.cleanup()

    async def _alert(self, live: dict) -> None:
        thr = self.pos.get("alert_usd")
        if "pnl" not in live:
            return
        self._conf.add(live["pnl"])
        held, at = self._conf.low(), self.rec.get("at")
        if thr is None or held is None:
            return
        if held >= thr and (at is None or held >= at + ESCALATION_USD):
            now = time.time()
            if at is not None and now - float(self.rec.get("pushed") or 0) < PUSH_GAP_S:
                return
            self.store.update("hedge", at=round(held, 2), pushed=now)
            if self.push is not None:
                await self.push.send(f"Хедж KNTQ: PnL {live['pnl']:+,.2f}$ ({live['pnl_pct']:+.2f}%)",
                                f"Продаж {live['venue']} {live['spot_px']:.5f}, відкуп шорта {live['close_px']:.5f}. "
                                f"Поріг {thr:,.0f}$.", url=AFTER_URL, url_title="Aftermath KNTQ", only=OWNER)
            log.info("hedge alert pnl %+.2f", live["pnl"])
        elif at is not None and held < thr - 5:
            self.store.update("hedge", at=None)

    # ---------- web ----------

    def _ok(self, request: web.Request) -> bool:
        return secrets.compare_digest(request.query.get("k", ""), self.key())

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

    async def _state(self, request: web.Request) -> web.Response:
        if not self._ok(request):
            return web.json_response({"error": "bad key"}, status=403)
        return web.json_response({"pos": self.pos, "live": self.live, "venues": VENUES,
                                  "fee_after": AFTER_TAKER_PCT, "fee_hl": self.cfg.taker_fee_pct,
                                  "now": time.time()})

    async def _save(self, request: web.Request) -> web.Response:
        if not self._ok(request):
            return web.json_response({"error": "bad key"}, status=403)
        try:
            b = await request.json()
            pos = {"spot_qty": float(b["spot_qty"]), "spot_cost": float(b["spot_cost"]),
                   "short_qty": float(b["short_qty"]), "short_entry": float(b["short_entry"]),
                   "venue": b.get("venue") if b.get("venue") in VENUES else "hyperevm",
                   "extra": float(b.get("extra") or 0),
                   "alert_usd": None if b.get("alert_usd") in (None, "") else float(b["alert_usd"])}
            if min(pos["spot_qty"], pos["spot_cost"], pos["short_qty"], pos["short_entry"]) <= 0:
                raise ValueError("non-positive")
        except (ValueError, KeyError, TypeError, json.JSONDecodeError):
            return web.json_response({"error": "перевір цифри"}, status=400)
        self.store.update("hedge", pos=pos, at=None)
        self._conf.reset()
        await self.store.save_settings()
        live = await self.price()
        if live:
            self.live = live
        return web.json_response({"ok": True, "pos": pos, "live": self.live})

    async def _testpush(self, request: web.Request) -> web.Response:
        if not self._ok(request):
            return web.json_response({"error": "bad key"}, status=403)
        ok = False
        if self.push is not None:
            ok = await self.push.send("Хедж KNTQ: тест", "Pushover з калькулятора працює.", only=OWNER)
        return web.json_response({"ok": bool(ok)})

    # ---------- /calc ----------

    async def command(self, new: bool) -> None:
        if new:
            self.store.update("hedge", key=secrets.token_urlsafe(18))
            await self.store.save_settings()
        dom = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "").strip()
        if not dom:
            await self.tg.send("Калькулятор хеджа запущений, але в сервісу ще нема публічного домену Railway.")
            return
        # the link carries the key: it goes to the owner's private chat, never to the group
        r = await self.tg.call("sendMessage", chat_id=OWNER, disable_web_page_preview=True, parse_mode="HTML",
                               text=f"🧮 Калькулятор хеджа Elysium → Aftermath:\n"
                                    f"https://{dom}/?k={self.key()}\n"
                                    "Посилання з ключем, не кидай його нікуди. <code>/calc new</code> — новий ключ, "
                                    "старе перестане працювати.")
        await self.tg.send("🧮 Посилання на калькулятор хеджа скинув власнику в особисті." if r.get("ok") else
                           "Не можу написати власнику в особисті: відкрий бота в лс і натисни Start, потім /calc.")
