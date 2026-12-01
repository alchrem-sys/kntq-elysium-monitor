"""Hedge PnL calculator, per person (python3 test_hedge.py)."""
import asyncio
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
    assert H.OWNER in h.users() and h.users()[H.OWNER]["pos"]["spot_cost"] == 2715.0
    await h._funding()
    live = await h.price(h.user(H.OWNER)["pos"], BOOK)
    p = H.OWNER_START
    spot = p["spot_qty"] * 0.272
    close = (5000 * 0.272 + (p["short_qty"] - 5000) * 0.275) * 1.00045
    short = p["short_qty"] * p["short_entry"] * (1 - 0.00045) - close
    assert abs(live["pnl"] - (spot - p["spot_cost"] + short)) < 1e-3, live
    assert abs(live["fund_8h_pct"] - (-8.7e-6 * 800)) < 1e-12 and live["fund_day_usd"] > 0
    print("owner pnl %+.2f, funding %+.4f%%/8h = $%.2f/day" % (live["pnl"], live["fund_8h_pct"], live["fund_day_usd"]))
    # /calc gives each person their own key in DM; group never sees the link
    await h.command(H.OWNER, "льоша", False)
    await h.command("555", "друг", False)
    k1, k2 = h.user(H.OWNER)["key"], h.user("555")["key"]
    assert k1 != k2 and tg.calls[0]["chat_id"] == H.OWNER and k1 in tg.calls[0]["text"]
    assert all(k1 not in m and k2 not in m for m in tg.msgs)
    await h.serve()
    async with httpx.AsyncClient(base_url="http://127.0.0.1:8765") as c:
        assert (await c.get("/api/state", params={"k": "nope"})).status_code == 403
        s2 = (await c.get("/api/state", params={"k": k2})).json()
        assert s2["pos"] == {} and s2["pushover"] == "ключ з бота"
        bad = await c.post("/api/position", params={"k": k2}, json={"spot_qty": 1, "spot_cost": 1, "short_qty": 1,
                                                                     "short_entry": 1, "pushover_key": "short"})
        assert bad.status_code == 400
        rej = await c.post("/api/position", params={"k": k2}, json={"spot_qty": 1, "spot_cost": 1, "short_qty": 1,
                                                                     "short_entry": 1, "pushover_key": "b" * 30})
        assert rej.status_code == 400 and "не прийняв" in rej.json()["error"]
        r = await c.post("/api/position", params={"k": k2}, json={
            "spot_qty": "1 000", "spot_cost": "250", "short_qty": 1000, "short_entry": "0,28", "venue": "hl",
            "extra": 1, "tp_usd": 5, "sl_usd": -100, "fund_usd": "0.01", "pushover_key": "a" * 30})
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["pos"]["sl_usd"] == 100 and j["pushover"].endswith("aaaa") and j["live"]["venue"] == "HL спот"
        s1 = (await c.get("/api/state", params={"k": k1})).json()
        assert s1["pos"]["spot_cost"] == 2715.0          # the owner's numbers untouched
    # friend: TP after 3 quotes (pnl ~ +27), funding push at once (cost > $0.01/day), to his own key
    await h.round()
    sent_fund = [t for k, t in push.sent if k == "a" * 30 and "Фандинг" in t]
    assert sent_fund and not any("Хедж KNTQ: PnL" in t for _, t in push.sent)
    await h.round(); await h.round()
    assert any(k == "a" * 30 and "PnL" in t for k, t in push.sent), push.sent
    n = len(push.sent)
    await h.round()
    assert len(push.sent) == n                          # no repeat
    # stop loss: price collapses
    h.core.bid = "0.10"
    for _ in range(3):
        await h.round()
    assert any("стоп" in t for _, t in push.sent), push.sent
    await h._runner.cleanup()
    print("ok")

asyncio.run(main())
