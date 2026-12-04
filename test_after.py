"""Elysium (Kyber) buy -> Aftermath short spread (python3 test_after.py)."""
import asyncio
import os

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "x"); os.environ.setdefault("TELEGRAM_CHAT_ID", "1")
import after as A  # noqa: E402

BOOK = {"bids": [{"price": 0.30, "size": 10000}, {"price": 0.29, "size": 100000}],
        "asks": [{"price": 0.31, "size": 10000}]}


class Store:
    def __init__(self): self.d = {}
    def get(self, f): return self.d.setdefault(f, {})
    def update(self, f, **v): self.d.setdefault(f, {}).update(v)
    async def save_settings(self): pass


class TG:
    def __init__(self): self.msgs, self.calls = [], []
    async def send(self, t, *a, **k): self.msgs.append((t, a))
    async def call(self, method, **k):
        self.calls.append((method, k))
        return {"ok": True, "result": {"message_id": 77}}


class Markets:
    px = 0.27
    sell_px = 0.26
    async def quote_elysium(self, ti, to, raw, soft=False, base=None):
        if ti == A.KNTQ_ELYSIUM:
            assert to == A.USDC_ELYSIUM
            return int(int(raw) / 1e18 * self.sell_px * 1e6), 1
        assert ti == A.USDC_ELYSIUM and to == A.KNTQ_ELYSIUM
        return int(int(raw) / 1e6 / self.px * 1e18), 1


class Core:
    async def sides(self):
        return [[{"px": "0.265", "sz": "1000000"}], [{"px": "0.27", "sz": "1000000"}]]


class Cfg:
    taker_fee_pct = 0.035


async def main():
    assert A.PUSH_AFTER_RE.match("/push after 5").group(1) == "5"
    assert A.PUSH_AFTER_RE.match("/push after").group(1) is None
    assert not A.PUSH_AFTER_RE.match("/pushover abc")
    st, tg, pushes, mk = Store(), TG(), [], Markets()
    async def push(t, m, **k): pushes.append(t)
    st.update("after", size=3000.0)
    a = A.AfterScan(Cfg(), mk, None, st, tg, push)
    async def book():
        return BOOK
    a.raw_book = book
    s = await a.round()
    qty = 3000 / 0.27                      # 11111 KNTQ: 10000 at 0.30 + 1111 at 0.29
    exp = (10000 * 0.30 + (qty - 10000) * 0.29) * (1 - 0.00045)
    assert abs(s["pct"] - (exp / 3000 - 1) * 100) < 1e-9 and s["worst"] == 0.29, s
    assert "Kyber Elysium → шорт After" in a.lines()[0] and "+" in a.lines()[0]
    # alert from 5%: needs 3 quotes in a row (one is already in)
    await a.command("5")
    await a.round()
    assert not pushes
    await a.round()
    assert len(pushes) == 1 and any("🔀" in m[0] for m in tg.msgs), pushes
    await a.round()
    assert len(pushes) == 1                # no repeat at the same level
    # Elysium gets expensive: spread collapses, re-armed
    mk.px = 0.31
    await a.round()
    assert a.rec["at"] is None             # a dip under the threshold re-arms it
    print(a.lines()[0])

    # --- own pin, $500 chunks, out legs, MM filter, /in PnL ---
    NORMAL = {"bids": [{"price": 0.20874, "size": 977}, {"price": 0.20840, "size": 974}, {"price": 0.20827, "size": 994},
                       {"price": 0.20772, "size": 933}],
              "asks": [{"price": 0.20965, "size": 183}, {"price": 0.20987, "size": 5008}, {"price": 0.21058, "size": 5025}]}
    WIDE = {"bids": [{"price": 0.20944, "size": 48}, {"price": 0.20665, "size": 922}, {"price": 0.20601, "size": 919}],
            "asks": [{"price": 0.21031, "size": 184}, {"price": 0.21081, "size": 48}, {"price": 0.21333, "size": 5075},
                     {"price": 0.21397, "size": 5090}]}
    st2, tg2 = Store(), TG()
    b = A.AfterScan(Cfg(), mk, None, st2, tg2, None, Core())
    assert b.size == 500.0
    cur = {"ob": NORMAL}
    async def book2():
        return cur["ob"]
    b.raw_book = book2
    mk.px, mk.sell_px = 0.195, 0.194
    ob = await b.book()
    assert ob["bids"] is NORMAL["bids"] and ob["asks_age"] == 0 and not ob.get("bids_wide")
    cur["ob"] = WIDE                                  # the market maker pulls its quotes 1.5% away
    ob = await b.book()
    assert ob["bids"] is NORMAL["bids"] and ob["asks"] is NORMAL["asks"], "last normal sides kept"
    assert ob["bids_age"] >= 0 and "bids_age" in ob
    b2 = A.AfterScan(Cfg(), mk, None, Store(), TG(), None, Core())
    b2.raw_book = book2
    ob = await b2.book()
    assert ob.get("bids_wide") and ob.get("asks_wide")  # never saw a normal one: raw, flagged
    cur["ob"] = NORMAL
    s = await b.round()
    q = 500 / 0.195
    assert abs(s["qty"] - q) < 1e-6
    exp_close = A.walk_qty(NORMAL["asks"], q)[0] * 1.00045 / q
    assert abs(s["close"] - exp_close) < 1e-12 and abs(s["el_px"] - 0.194) < 1e-6
    assert abs(s["out_pct"] - (0.194 / exp_close - 1) * 100) < 1e-6
    assert abs(s["hl_px"] - 0.265 * (1 - 0.00035)) < 1e-12 and s["br_pct"] > 0
    # /in 8 25000
    m = A.IN_RE.match("/in 8 25,000")
    await b.in_command(m)
    r = b.rec
    assert r["in_pct"] == 8 and r["in_qty"] == 25000 and r["in_px"] is None
    p = b.pnl()
    gap = 25000 * s["buy"] * 0.08 - 25000 * s["buy"] * 1.08 * 0.00045
    assert abs(p["el"] - (gap - 25000 * (s["close"] - s["el_px"]))) < 1e-6
    assert abs(p["br"] - (gap - 25000 * (s["close"] - s["hl_px"]))) < 1e-6
    await b.in_command(A.IN_RE.match("/in 8 25000 0.199"))
    assert b.pnl()["b"] == 0.199
    txt = b.render()
    print(txt)
    assert "IN " in txt and "OUT " in txt and "After шорт" in txt and "PnL EL - " in txt and "PnL Bridge - " in txt
    cur["ob"] = WIDE
    await b.round()
    assert "розсунув" in b.render()
    # the pin: sent once, pinned, then edited
    await b.pin_command(None)
    meth = [c[0] for c in tg2.calls]
    assert "sendMessage" in meth and "pinChatMessage" in meth and b.rec["message_id"] == 77
    kb = [c[1]["reply_markup"] for c in tg2.calls if c[0] == "sendMessage"][0]["inline_keyboard"]
    assert any("aftermath" in x["url"] for row in kb for x in row) and any("kyberswap" in x["url"] for row in kb for x in row)
    await b._maybe_publish(force=True)
    assert tg2.calls[-1][0] == "editMessageText"
    await b.in_command(A.IN_RE.match("/in off"))
    assert b.pnl() is None and "/in 8 25000" in b.render()
    print("ok")

asyncio.run(main())
