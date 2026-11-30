"""Base DEX -> HL spread: quote, per-person pushes, its own pin. Numbers from 29.11 (3k USDC -> 14,189.44 KNTQ)."""
import asyncio
import os
os.environ.update(TELEGRAM_BOT_TOKEN="t", TELEGRAM_CHAT_ID="@t", REDIS_URL="rediss://unused")
from base import BASE_RE, KYBER_BASE, PINBASE_RE, BaseScan, sell_into  # noqa: E402
import main  # noqa: E402,F401


class Cfg:
    taker_fee_pct = 0.035


class Mk:
    def __init__(self):
        self.out = 14189436622799123000000
        self.calls = []

    async def quote_elysium(self, tin, tout, raw, soft=False, base=None):
        self.calls.append((tin, tout, raw, soft, base))
        return (self.out, 2) if self.out else None


class Core:
    def __init__(self):
        self.bids = [{"px": "0.21229", "sz": "1392.34"}, {"px": "0.2122", "sz": "8000"}, {"px": "0.2120", "sz": "20000"}]

    async def sides(self):
        return self.bids, [{"px": "0.21251", "sz": "1"}]


class Store:
    def __init__(self):
        self.d = {}

    def get(self, f):
        return self.d.setdefault(f, {})

    def update(self, f, **kw):
        self.get(f).update(kw)

    async def save_settings(self):
        pass


class Tg:
    def __init__(self):
        self.sent, self.calls = [], []

    async def send(self, t, buttons=None):
        self.sent.append(t)

    async def call(self, method, **kw):
        self.calls.append((method, kw))
        return {"ok": True, "result": {"message_id": 77}}


class Push:
    def __init__(self):
        self.sent = []

    def users(self):
        return {"111": "k1"}

    async def send(self, title, msg, priority=None, url=None, url_title=None, only=None):
        self.sent.append((only, title))
        return True


async def run():
    assert sell_into([{"px": "1", "sz": "2"}], 3) is None
    st, tg, mk, core, push = Store(), Tg(), Mk(), Core(), Push()
    b = BaseScan(Cfg(), mk, core, st, tg, push)
    from confirm import Confirm; b._conf = Confirm(1)  # these tests check the alert logic one quote at a time; the 3-quote gate has test_confirm.py
    assert not b.active
    # /pinbase 3000 posts and pins its own message
    assert await b.pin_command("3000")
    assert mk.calls[-1][4] == KYBER_BASE and mk.calls[-1][2] == str(3000 * 10**6) and mk.calls[-1][3]
    s = b.snap
    print(b.render())
    assert abs(s["buy_px"] - 3000 / 14189.4366) < 1e-6 and -2 < s["pct"] < 2
    assert [c[0] for c in tg.calls[:2]] == ["sendMessage", "pinChatMessage"] and st.get("base")["message_id"] == 77
    # /base 1 from two people; only the one who asked gets the push
    await b.command("1", "111", "Льоша")
    await b.command("3", "222", "Друг")
    assert "Pushover" in tg.sent[-1]            # 222 has no key: warned
    mk.out = int(mk.out * 1.015)               # Base 1.5% cheaper: more KNTQ for the same USDC
    await b.round()
    assert b.snap["pct"] >= 1 and push.sent == [("111", push.sent[0][1])], push.sent
    await b.round()
    assert len(push.sent) == 1                  # same level: nothing new
    await b.command("off", "111", "Льоша")
    assert "111" not in b.subs and "222" in b.subs
    await b.command(None, "222", "Друг")
    print(tg.sent[-1])
    assert BASE_RE.match("/base 1").group(1) == "1" and BASE_RE.match("/base off") and BASE_RE.match("/base")
    assert PINBASE_RE.match("/pinbase 3000").group(1) == "3000" and PINBASE_RE.match("/pinbase 3k")
    assert await b.pin_command("off") and not st.get("base")["on"] and b.active   # 222 still subscribed
    print("base ok")

asyncio.run(run())
