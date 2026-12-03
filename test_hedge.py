"""Hedge PnL calculator, per person (python3 test_hedge.py)."""
import asyncio
import time
import os

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "x"); os.environ.setdefault("TELEGRAM_CHAT_ID", "1")
os.environ["PORT"] = "8765"
os.environ["RAILWAY_PUBLIC_DOMAIN"] = "calc.example"
import httpx  # noqa: E402

import hedge as H  # noqa: E402

BOOK = {"bids": [{"price": 0.270, "size": 50000}], "asks": [{"price": 0.272, "size": 5000}, {"price": 0.275, "size": 50000}]}


class Store:
    def __init__(self): self.d = {}
    def get(self, f): return self.d.setdefault(f, {})
    def update(self, f, **v): self.d.setdefault(f, {}).update(v)
    async def save_settings(self): pass


class Markets:
    px = 0.272
    async def quote_hyperevm(self, ti, to, raw):
        return int(int(raw) / 1e18 * self.px * 1e6), 1
    async def quote_elysium(self, *a, **k): return None


class Resp:
    def __init__(self, j): self._j = j
    def json(self): return self._j


class AfterHttp:
    rate = -8.7e-6
    async def post(self, url, json=None, timeout=None):
        return Resp({"marketDatas": [{"market": {"estimatedFundingRate": self.rate, "nextFundingTimestampMs": "1796097600000n"}}]})


class After:
    http = AfterHttp()
    async def book(self): return BOOK


class Core:
    bid = "0.271"
    async def sides(self): return ([{"px": self.bid, "sz": "100000"}], [{"px": "0.272", "sz": "100000"}])


class Push:
    app_token, priority = "tok", 0
    def __init__(self): self.sent = []
    def users(self): return {"555": "u" * 30}
    async def validate(self, key): return (key != "b" * 30, "bad")
    async def _send_one(self, key, title, msg, prio, url, ut): self.sent.append((key, title)); return True


class TG:
    def __init__(self): self.calls, self.msgs = [], []
    async def call(self, m, **k): self.calls.append(k); return {"ok": True}
    async def send(self, t, *a, **k): self.msgs.append(t)


class Cfg:
    taker_fee_pct = 0.035


async def main():
    st, push, tg = Store(), Push(), TG()
    h = H.HedgeCalc(Cfg(), Markets(), Core(), After(), st, tg, push)
    o = h.user(H.OWNER)["pos"]
    assert o["spot_cost"] == 2510.0 and o["short_entry"] == 0.23861 and o["venue"] == "elysium"
    assert H.HedgeCalc(Cfg(), Markets(), Core(), After(), st, tg, push).user(H.OWNER)["pos"] == o  # once only
    p = {**H.OWNER_START}
    await h._funding()
    live = await h.price(p, BOOK)
    spot = p["spot_qty"] * 0.272
    close = (5000 * 0.272 + (p["short_qty"] - 5000) * 0.275) * 1.00045
    short = p["short_qty"] * p["short_entry"] * (1 - 0.00045) - close
    assert abs(live["pnl"] - (spot - p["spot_cost"] + short)) < 1e-3, live
    assert abs(live["fund_8h_pct"] - (-8.7e-6 * 800)) < 1e-12 and live["fund_day_usd"] > 0
    # /calc: private chat only, link back to that chat, the group hears nothing
    await h.command("777", "група", False, private=False)
    assert not tg.calls and not tg.msgs and "777" not in h.users()
    await h.command(H.OWNER, "льоша", False, private=True)
    await h.command("555", "друг", False, private=True)
    k1, k2 = h.user(H.OWNER)["key"], h.user("555")["key"]
    assert k1 != k2 and tg.calls[0]["chat_id"] == H.OWNER and k1 in tg.calls[0]["text"]
    assert tg.calls[1]["chat_id"] == "555" and not tg.msgs
    assert H.CALC_RE.match("/calc") and H.CALC_RE.match("/calc new").group(1) and H.CALC_RE.match("/calc 2")
    await h.serve()
    async with httpx.AsyncClient(base_url="http://127.0.0.1:8765") as c:
        assert (await c.get("/api/state", params={"k": "nope"})).status_code == 403
        s2 = (await c.get("/api/state", params={"k": k2})).json()
        assert s2["pos"] == {} and s2["pushover"] == "ключ з бота"
        # Pushover first, with no position yet
        bad = await c.post("/api/alerts", params={"k": k2}, json={"pushover_key": "short"})
        assert bad.status_code == 400
        rej = await c.post("/api/alerts", params={"k": k2}, json={"pushover_key": "b" * 30})
        assert rej.status_code == 400 and "не прийняв" in rej.json()["error"]
        r = await c.post("/api/alerts", params={"k": k2}, json={"pushover_key": "a" * 30, "tp_usd": 5,
                                                                 "sl_usd": -100, "fund_usd": "0.01"})
        assert r.status_code == 200 and r.json()["pushover"].endswith("aaaa"), r.text
        assert r.json()["pos"]["sl_usd"] == 100
        assert (await c.post("/api/add", params={"k": k2}, json={"add_qty": 1, "add_cost": 1})).status_code == 400
        r = await c.post("/api/position", params={"k": k2}, json={
            "spot_qty": "1 000", "spot_cost": "250", "short_qty": 1000, "short_entry": "0,28", "venue": "hl", "extra": 1})
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["pos"]["tp_usd"] == 5 and j["live"]["venue"] == "HL спот"     # alerts kept
        # edit one field, keep the rest
        r = await c.post("/api/position", params={"k": k2}, json={**{f: j["pos"][f] for f in H.POS_FIELDS},
                                                                   "short_entry": "0.29", "venue": "hl", "extra": 1})
        assert r.json()["pos"]["short_entry"] == 0.29 and r.json()["pos"]["tp_usd"] == 5
        # top-up: averages
        assert (await c.post("/api/add", params={"k": k2}, json={"add_qty": 500})).status_code == 400
        r = await c.post("/api/add", params={"k": k2}, json={"add_qty": "500", "add_cost": "100",
                                                              "add_short": 1000, "add_px": "0,27"})
        q = r.json()["pos"]
        assert q["spot_qty"] == 1500 and q["spot_cost"] == 350 and q["short_qty"] == 2000
        assert abs(q["short_entry"] - 0.28) < 1e-12, q
        # back to the friend's test numbers
        await c.post("/api/position", params={"k": k2}, json={"spot_qty": 1000, "spot_cost": 250, "short_qty": 1000,
                                                              "short_entry": 0.28, "venue": "hl", "extra": 1})
        s1 = (await c.get("/api/state", params={"k": k1})).json()
        assert s1["pos"]["spot_cost"] == 2510.0          # the owner's numbers untouched
        # turning a push off: empty field
        r = await c.post("/api/alerts", params={"k": k1}, json={"tp_usd": "", "sl_usd": "", "fund_usd": ""})
        assert r.json()["pos"]["tp_usd"] is None and r.json()["pushover"] == ""
    # pricing budget: a closed page without alerts is not priced; open pages are
    h._seen.pop(H.OWNER, None); h._quoted.clear(); h.live.clear()
    await h.round()
    assert H.OWNER not in h.live and "555" in h.live
    h._quoted.clear()
    # friend: TP after 3 quotes (pnl ~ +27), funding push at once (cost > $0.01/day), to his own key
    sent_fund = [t for k, t in push.sent if k == "a" * 30 and "Фандинг" in t]
    assert sent_fund and not any("Хедж KNTQ: PnL" in t for _, t in push.sent)
    for _ in range(2):
        h._quoted.clear(); await h.round()
    assert any(k == "a" * 30 and "PnL" in t for k, t in push.sent), push.sent
    n = len(push.sent)
    h._quoted.clear(); await h.round()
    assert len(push.sent) == n                          # no repeat
    await h.round()                                     # too soon: not re-priced
    h.core.bid = "0.10"
    for _ in range(3):
        h._quoted.clear(); await h.round()
    assert any("стоп" in t for _, t in push.sent), push.sent
    # funding: nothing in the PnL until a tick passes; then -rate * qty * mid per tick
    h.core.bid = "0.271"
    base = (await h.price(h.user("555")["pos"], BOOK))["pnl"]
    assert h.user("555")["pos"].get("fund_paid", 0) == 0
    st.update("hedge", fund_seen={"rate_h": -1e-4, "next": time.time()}, fund_tick=0)  # tick just passed
    h._fund_at = 0; await h._funding()
    q = h.user("555")["pos"]
    mid = (0.270 + 0.272) / 2
    assert abs(q["fund_paid"] - 1e-4 * 1000 * mid) < 1e-9 and q["fund_n"] == 1, q
    assert abs((await h.price(q, BOOK))["pnl"] - (base - q["fund_paid"])) < 1e-9
    h._fund_at = 0; await h._funding()                                   # same tick: not again
    assert h.user("555")["pos"]["fund_n"] == 1
    # manual correction / reset from the form
    async with httpx.AsyncClient(base_url="http://127.0.0.1:8765") as c:
        r = await c.post("/api/position", params={"k": k2}, json={**{f: q[f] for f in H.POS_FIELDS},
                                                                   "venue": "hl", "extra": 1, "fund_paid": "3,5"})
        assert r.json()["pos"]["fund_paid"] == 3.5 and r.json()["live"]["fund_paid"] == 3.5
        r = await c.post("/api/position", params={"k": k2}, json={**{f: q[f] for f in H.POS_FIELDS},
                                                                   "venue": "hl", "fund_paid": ""})
        assert r.json()["pos"]["fund_paid"] == 0 and r.json()["pos"]["fund_n"] == 0
    await h._runner.cleanup()
    print("ok")

asyncio.run(main())
