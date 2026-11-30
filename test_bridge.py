"""Bridge time watch: first read is silent, a change is announced with how much faster."""
import asyncio
import os
os.environ.update(TELEGRAM_BOT_TOKEN="t", TELEGRAM_CHAT_ID="@t", REDIS_URL="rediss://unused")
import bridgewatch as B  # noqa: E402
import main  # noqa: E402,F401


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
        self.sent = []

    async def send(self, t, buttons=None):
        self.sent.append(t)


class W(B.BridgeWatch):
    confirm = 86400

    async def read(self):
        return {"rollup": "0x508c", "confirm": self.confirm, "min_assert": 75, "impl": "0xede",
                "block_s": 0.984, "ts": 0}


async def run():
    pushes = []

    async def push(t, m, *a, **k):
        pushes.append(t)
    st, tg = Store(), Tg()
    w = W(st, tg, None, push)
    await w.step()
    assert not tg.sent and st.get("bridge")["confirm"] == 86400
    await w.step()
    assert not tg.sent
    w.confirm = 3600                         # 1 hour instead of a day
    await w.step()
    print(tg.sent[-1])
    assert "пришвидшили на 22.6 год" in tg.sent[-1] and "96%" in tg.sent[-1] and pushes
    w.confirm = 7200
    await w.step()
    assert "сповільнили на 59 хв" in tg.sent[-1], tg.sent[-1]
    await w.command()
    print(tg.sent[-1])
    print("bridge ok")

asyncio.run(run())
