"""DEX spread: Kyber HyperEVM quote of 2026-11-26 (5000 USDC -> 32,022.42 KNTQ) against an Elysium sell."""
import asyncio, os, time
os.environ.update(TELEGRAM_BOT_TOKEN="t", TELEGRAM_CHAT_ID="@t", REDIS_URL="rediss://unused")
from config import KNTQ_HYPEREVM, USDC_HYPEREVM  # noqa: E402
from dex import DEX_RE, DexScan  # noqa: E402
import commands  # noqa: E402,F401  (imports resolve)
import main  # noqa: E402,F401


class Cfg:
    clear_margin_pct = 0.4
    notional_usd = 3000.0


class Mk:
    def __init__(self):
        self.out, self.calls = 32022423805694871867320, []

    async def quote_hyperevm(self, tin, tout, raw):
        self.calls.append((tin, tout, raw))
        assert tin == USDC_HYPEREVM and tout == KNTQ_HYPEREVM
        return (self.out, 9) if self.out else None


class Store:
    def __init__(self): self.data = {}
    def get(self, f): return self.data.setdefault(f, {})
    def update(self, f, **kw): self.get(f).update(kw)


class Tg:
    def __init__(self): self.sent = []
    async def send(self, text, buttons=None): self.sent.append(text); return True


async def run():
    pushes, tg, st, mk = [], Tg(), Store(), Mk()
    snap = {}

    async def push(title, message, priority=None, url=None, url_title=None): pushes.append(title)
    d = DexScan(Cfg(), mk, st, tg, push, lambda: snap, lambda: 5000.0)
    from confirm import Confirm; d._conf = Confirm(1)  # these tests check the alert logic one quote at a time; the 3-quote gate has test_confirm.py
    assert await d.round() is None and not mk.calls              # no Elysium quote yet: no Kyber call
    # HL lap of $5000 bought 31,900 KNTQ, Elysium paid 5,050 USDC for them -> HL spread +1.00%
    snap.update(spread=1.0, spread_ts=time.time(), buy_px=0.15674, size=5000.0, sell_used=5050.0, qty=31900.0)
    s = await d.round()
    exp = 100 * (5050 / 31900 * 32022.4238 / 5000 - 1)
    assert abs(s["pct"] - exp) < 1e-3 and s["hl_pct"] == 1.0, s
    assert d.pct == 2.0 and not tg.sent                         # +1.38% < 2%: quiet
    print("\n".join(d.lines()))
    # DEX gets dumped on: 5% more KNTQ for the same USDC -> above 2%
    mk.out = int(mk.out * 1.02)
    s = await d.round()
    assert s["pct"] >= 2.0 and len(tg.sent) == 1 and pushes == [f"KNTQ ДЕКС спред {s['pct']:+.2f}%"], (s, tg.sent)
    assert "ДЕКС краще на" in tg.sent[0]
    print(tg.sent[0])
    await d.round()
    assert len(tg.sent) == 1                                    # same level: no repeat
    mk.out = int(mk.out * 1.006)
    await d.round()
    assert len(tg.sent) == 2 and len(pushes) == 1               # +0.5% higher: message again, push muted
    # re-arm below threshold - margin
    mk.out = 32022423805694871867320
    await d.round()
    assert st.get("dex")["at"] is None
    # Kyber refuses: nothing, no crash
    mk.out = None
    assert await d.round() is None
    # stale KNTQ quote: no call
    n = len(mk.calls); snap["spread_ts"] = time.time() - 120
    assert await d.round() is None and len(mk.calls) == n
    # commands
    assert DEX_RE.match("/dex").group(1) is None and DEX_RE.match("/dex 2.5").group(1) == "2.5"
    assert DEX_RE.match("/dex off").group(1) == "off" and DEX_RE.match("/dex@bot 3%")
    assert await d.command("3") and d.pct == 3.0
    assert await d.command("off") and d.pct is None
    print("dex ok")

asyncio.run(run())
