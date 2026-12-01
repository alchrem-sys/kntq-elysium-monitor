"""Offline checks for the MONTRA Elysium <-> MEXC scan (python3 test_montra.py)."""
import asyncio

import dexmexc as montra
from dexmexc import DexMexcScan, walk, MONTRA, LIQUIDV

BOOK = {"bids": [["0.03100", "10000"], ["0.03000", "100000"]],
        "asks": [["0.03200", "10000"], ["0.03300", "100000"]]}


class Store:
    def __init__(self): self.d = {}
    def get(self, f): return self.d.setdefault(f, {})
    def update(self, f, **v): self.d.setdefault(f, {}).update(v)
    async def save_settings(self): pass


class Markets:
    async def quote_elysium(self, ti, to, raw, soft=False, base=None):
        if ti.lower() == montra.USDC_ELYSIUM.lower():      # USDC -> MONTRA at 0.02900
            return int(int(raw) / 1e6 / 0.029 * 1e18), 2
        return int(int(raw) / 1e18 * 0.0295 * 1e6), 2      # MONTRA -> USDC at 0.02950


class Push:
    def __init__(self): self.sent = []
    def users(self): return {"1"}
    async def send(self, title, msg, **kw): self.sent.append((title, kw))


class TG:
    def __init__(self): self.msgs = []
    async def send(self, t, *a, **k): self.msgs.append(t)
    async def call(self, m, **k): return {"ok": True, "result": {"message_id": 7}}


async def main():
    # walk
    assert walk(BOOK["bids"], qty=5000) == (5000, 155.0, 0.031)
    q, u, w = walk(BOOK["asks"], usd=320 + 33)
    assert abs(q - 11000) < 1e-6 and w == 0.033
    assert walk([["1", "1"]], qty=5) is None
    # regexes
    MONTRA_RE, PINMONTRA_RE = MONTRA.cmd_re(), MONTRA.pin_re()
    assert MONTRA_RE.match("/montra 3").group(1) == "3" and MONTRA_RE.match("/montra").group(1) is None
    assert PINMONTRA_RE.match("/pinmontra 1k").group(1) == "1k" and not MONTRA_RE.match("/pinmontra 5")
    assert LIQUIDV.cmd_re().match("/liquidv 20") and not LIQUIDV.cmd_re().match("/montra 20")

    store, push, tg = Store(), Push(), TG()
    s = DexMexcScan(MONTRA, None, None, None, store, tg, push)
    mk = Markets()
    async def q(ti, to, raw):
        r = await mk.quote_elysium(ti, to, raw)
        return (r[0], "OpenOcean") if r else None
    s.quote = q

    async def book():
        return BOOK
    s._book = book
    store.update("montra", size=300.0)
    snap = await s.round()
    dm, md = snap["dm"], snap["md"]
    # 300 USDC -> 10344.8 MONTRA, sold into 0.031 bids -> 320.69 * (1-0.0005)
    qty = 300 / 0.029
    exp = (10000 * 0.031 + (qty - 10000) * 0.030) * 0.9995
    assert abs(dm["pct"] - (exp / 300 - 1) * 100) < 1e-6 and dm["worst"] == 0.03, dm
    # 300 USDT -> 9375 MONTRA at 0.032 asks (minus fee), sold at 0.0295
    assert abs(md["pct"] - ((300 / 0.032 * 0.9995 * 0.0295) / 300 - 1) * 100) < 1e-4, md
    assert s.best()[0] == "dm"
    print("dm %+.2f%%  md %+.2f%%" % (dm["pct"], md["pct"]))

    # group alert: default 20% -> nothing at +6.7%; threshold 5% -> TG + Pushover to all once
    await s.round()
    assert not push.sent
    await s.command("5")
    await s.round()
    assert len(push.sent) == 1 and "ДЕКС → MEXC" in push.sent[0][0] and "only" not in push.sent[0][1], push.sent
    assert any("🚨" in m for m in tg.msgs)
    await s.round()
    assert len(push.sent) == 1
    # MEXC status: first read silent, then a change goes to TG + push
    s.key, s.secret = "k", "x"
    cfg = [{"coin": "MONTRA", "networkList": [{"netWork": "ELYSIUM", "depositEnable": False, "withdrawEnable": True}]}]
    async def conf():
        return cfg
    s._config = conf
    await s.check_status()
    assert len(push.sent) == 1 and "деп ⛔️" in s.status_line(), s.status_line()
    cfg[0]["networkList"][0]["depositEnable"] = True
    await s.check_status()
    assert len(push.sent) == 2 and "депозит" in push.sent[1][0] and any("ВІДКРИЛИ" in m for m in tg.msgs), push.sent
    await s.command("off")
    assert s.threshold is None
    # thin book on one side still renders
    async def thin():
        return {"bids": [["0.03", "10"]], "asks": BOOK["asks"]}
    s._book = thin
    await s.round()
    txt = s.render()
    assert "затонкий" in txt and "MEXC → ДЕКС" in txt, txt
    await s.pin_command("500")
    assert store.get("montra")["on"] and store.get("montra")["message_id"] == 7
    assert "ДЕКС: OpenOcean" in txt, txt
    print(txt)

    # LIQUIDV: only DEX -> MEXC, no reverse quote at all
    st2, push2, tg2 = Store(), Push(), TG()
    lq = DexMexcScan(LIQUIDV, None, None, None, st2, tg2, push2)
    lq.quote = q
    lq._book = book
    snap = await lq.round()
    assert "dm" in snap and "md" not in snap and st2.get("liquidv") == {}, snap
    t2 = lq.render()
    assert "MEXC → ДЕКС" not in t2 and "LIQUIDV: Elysium ДЕКС → MEXC" in t2 and "$100" in t2, t2
    assert len(lq._buttons()["inline_keyboard"][0]) == 1
    print(t2)
    print("ok")

asyncio.run(main())
