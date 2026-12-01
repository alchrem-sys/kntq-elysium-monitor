"""The 3-quotes-in-a-row gate on spread alerts (python3 test_confirm.py)."""
import asyncio
import os

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "x"); os.environ.setdefault("TELEGRAM_CHAT_ID", "1")
import main as M  # noqa: E402
from confirm import Confirm  # noqa: E402
from hyperliquid import Fill  # noqa: E402


class Store:
    def __init__(self): self.d = {"only": {"pct": 1.0}}
    def get(self, f): return self.d.setdefault(f, {})
    def update(self, f, **v): self.d.setdefault(f, {}).update(v)


class Tg:
    def __init__(self): self.n = 0
    async def send(self, *a, **k): self.n += 1


class Cfg:
    clear_margin_pct = 0.4


async def go():
    c = Confirm()
    for v in (2, 3):
        c.add(v)
    assert c.low() is None
    c.add(1.5)
    assert c.low() == 1.5 and c.high() == 3

    pushes = []
    async def push(*a, **k): pushes.append(a[0])
    M.push = push
    M._only_conf = Confirm()
    st, tg = Store(), Tg()
    fill = Fill(20000.0, 0.25, 5000.0, 0.25, 90000.0, True)
    tick = lambda sp: M.check_only(Cfg(), st, tg, sp, fill, 5000 * (1 + sp / 100), 5000.0)  # noqa: E731
    await tick(1.5); await tick(1.6)
    assert not pushes and tg.n == 0                 # two quotes above 1%: not yet
    await tick(0.8)                                 # dip below: the streak breaks
    await tick(1.5); await tick(1.5)
    assert not pushes
    await tick(1.7)                                 # third in a row above 1%
    assert len(pushes) == 1 and tg.n == 1 and abs(st.get("only")["fired_at"] - 1.5) < 1e-9, st.d
    print("ok")

asyncio.run(go())


async def rev():
    """/only rev: reverse KNTQ alert, 3 quotes below -N in a row, escalation, re-arm."""
    pushes = []
    async def push(*a, **k): pushes.append(a[0])
    M.push = push
    M._only_rev_conf = Confirm()
    st, tg = Store(), Tg()
    st.update("only", pct=None, rev_pct=3.0)
    fill = Fill(20000.0, 0.25, 5000.0, 0.25, 90000.0, True)
    tick = lambda sp: M.check_only_rev(Cfg(), st, tg, sp, fill, 5000 * (1 + sp / 100), 5000.0)  # noqa: E731
    await tick(-3.5); await tick(-4.0)
    assert not pushes and tg.n == 0
    await tick(-3.2)
    assert len(pushes) == 1 and "обернений" in pushes[0] and tg.n == 1 and st.get("only")["rev_at"] == -3.2
    await tick(-3.4)
    assert tg.n == 1                                 # not 1% deeper yet
    for v in (-4.5, -4.6, -4.4):
        await tick(v)
    assert tg.n == 2 and len(pushes) == 1           # deeper step: message, push muted for the hour
    await tick(-2.0)                                 # back above -3 + margin: re-armed
    assert st.get("only")["rev_at"] is None
    print("rev ok")

asyncio.run(rev())
