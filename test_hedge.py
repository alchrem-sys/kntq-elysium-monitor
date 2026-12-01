"""Hedge PnL calculator (python3 test_hedge.py)."""
import asyncio
import os

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "x"); os.environ.setdefault("TELEGRAM_CHAT_ID", "1")
os.environ["PORT"] = "8765"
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
        assert ti == H.KNTQ_HYPEREVM
        return int(int(raw) / 1e18 * self.px * 1e6), 1
    async def quote_elysium(self, *a, **k): return None


class After:
    async def book(self): return BOOK


class Core:
    async def sides(self): return ([{"px": "0.271", "sz": "100000"}], [{"px": "0.272", "sz": "100000"}])


class Push:
    def __init__(self): self.sent = []
    async def send(self, t, m, **k): self.sent.append((t, k)); return True


class Cfg:
    taker_fee_pct = 0.035


async def main():
    st, push, mk = Store(), Push(), Markets()
    h = H.HedgeCalc(Cfg(), mk, Core(), After(), st, None, push)
    live = await h.price()
    p = H.START
    spot = p["spot_qty"] * 0.272
    close = (5000 * 0.272 + (p["short_qty"] - 5000) * 0.275) * 1.00045
    short = p["short_qty"] * p["short_entry"] * (1 - 0.00045) - close
    assert abs(live["spot_out"] - spot) < 1e-3 and abs(live["short_pnl"] - short) < 1e-6, live
    assert abs(live["pnl"] - (spot - p["spot_cost"] + short)) < 1e-3
    print("pnl %+.2f (%+.2f%%), entry spread %+.2f%%" % (live["pnl"], live["pnl_pct"], live["entry_spread"]))
    # web: key required, save works, alert after 3 quotes
    await h.serve()
    k = h.key()
    async with httpx.AsyncClient(base_url="http://127.0.0.1:8765") as c:
        assert (await c.get("/api/state", params={"k": "nope"})).status_code == 403
        assert (await c.get("/")).status_code == 200
        r = await c.post("/api/position", params={"k": k}, json={"spot_qty": 1000, "spot_cost": 250, "short_qty": 1000,
                                                                  "short_entry": 0.28, "venue": "hl", "extra": 1,
                                                                  "alert_usd": 5})
        assert r.status_code == 200 and r.json()["live"]["venue"] == "HL спот", r.text
        bad = await c.post("/api/position", params={"k": k}, json={"spot_qty": "x"})
        assert bad.status_code == 400
        s = (await c.get("/api/state", params={"k": k})).json()
        assert s["pos"]["alert_usd"] == 5 and s["pos"]["venue"] == "hl"
    # HL: 1000*0.271*(1-0.00035)=270.905 - 250 = 20.9; short 1000*.28*(1-.00045)-272*1.00045 = 7.75; -1 extra
    for _ in range(2):
        await h._alert(await h.price())
    assert not push.sent
    await h._alert(await h.price())
    assert len(push.sent) == 1 and push.sent[0][1]["only"] == H.OWNER, push.sent
    await h._runner.cleanup()
    print("ok")

asyncio.run(main())
