"""ZeroRpcWatch offline (python3 test_zerorpc.py)."""
import asyncio

import zerorpc as Z


class Store:
    def __init__(self): self.d = {}
    def get(self, f): return self.d.setdefault(f, {})
    def update(self, f, **v): self.d.setdefault(f, {}).update(v)
    async def save_settings(self): pass


class TG:
    def __init__(self): self.msgs = []
    async def send(self, t, *a, **k): self.msgs.append(t)


class Resp:
    def __init__(self, code, body): self.status_code, self._b = code, body
    is_success = property(lambda s: s.status_code == 200)
    def json(self): return self._b


class Http:
    def __init__(self): self.live, self.meta, self.chains = set(), [], []
    async def post(self, url, json=None, timeout=None):
        return Resp(200, {"result": Z.CHAIN_HEX}) if url in self.live else Resp(403, {})
    async def get(self, url, timeout=None):
        if url == Z.METADATA_URL:
            return Resp(200, {"zerointerop": {"rpcs": [{"url": u} for u in self.meta]}})
        return Resp(200, [{"chainId": 33002, "rpc": self.chains}, {"chainId": 1, "rpc": ["https://x"]}])


async def main():
    http, st, tg, pushes = Http(), Store(), TG(), []
    async def push(t, m, **k): pushes.append(t)
    w = Z.ZeroRpcWatch(st, tg, http, push)
    await w.step()
    assert not tg.msgs and not pushes and w.found == []
    await w.command()
    assert "поки нема" in tg.msgs[-1]
    # LayerZero publishes an RPC in metadata, it starts answering
    http.meta = ["https://rpc.zero.example"]
    http.live = {"https://rpc.zero.example"}
    w._lists_at = None
    await w.step()
    assert w.found == ["https://rpc.zero.example"] and len(pushes) == 1 and "33002" in tg.msgs[-1], tg.msgs
    await w.step()
    assert len(pushes) == 1                       # once per URL
    # the known private host opens up too
    http.live.add("https://rudolph.zero.layerzero.network")
    await w.step()
    assert len(pushes) == 2 and len(w.found) == 2
    # a listed URL that answers a different chain id never counts
    http.chains = ["https://wrong.example"]
    w._lists_at = None
    orig = http.post
    async def post(url, json=None, timeout=None):
        return Resp(200, {"result": "0x1"}) if url == "https://wrong.example" else await orig(url, json, timeout)
    http.post = post
    await w.step()
    assert "https://wrong.example" not in w.found
    print("ok")

asyncio.run(main())
