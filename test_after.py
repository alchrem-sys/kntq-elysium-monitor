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


class TG:
    def __init__(self): self.msgs = []
    async def send(self, t, *a, **k): self.msgs.append((t, a))


class Markets:
    px = 0.27
    async def quote_elysium(self, ti, to, raw, soft=False, base=None):
        assert ti == A.USDC_ELYSIUM and to == A.KNTQ_ELYSIUM
        return int(int(raw) / 1e6 / self.px * 1e18), 1


class Cfg:
    taker_fee_pct = 0.035


async def main():
    assert A.PUSH_AFTER_RE.match("/push after 5").group(1) == "5"
    assert A.PUSH_AFTER_RE.match("/push after").group(1) is None
    assert not A.PUSH_AFTER_RE.match("/pushover abc")
    st, tg, pushes, mk = Store(), TG(), [], Markets()
    async def push(t, m, **k): pushes.append(t)
    a = A.AfterScan(Cfg(), mk, None, st, tg, push, lambda: 3000.0)
    async def book():
        return BOOK
    a.book = book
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
    print("ok")

asyncio.run(main())
