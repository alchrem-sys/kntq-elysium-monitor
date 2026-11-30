"""HYPE two-way spread with numbers recorded live on 2026-11-15 (HL book @107, Kyber Elysium quotes)."""
import asyncio
import os

os.environ.update(TELEGRAM_BOT_TOKEN="t", TELEGRAM_CHAT_ID="@t", REDIS_URL="rediss://unused")

from config import KYBER_NATIVE, USDC_ELYSIUM  # noqa: E402
from hype import HYPE_RE, HypeScan  # noqa: E402
from hyperliquid import HyperCore  # noqa: E402
from pin import SpreadPin  # noqa: E402

ASKS = [{"px": "66.002", "sz": "735.17"}, {"px": "66.01", "sz": "900"}]
BIDS = [{"px": "66.001", "sz": "0.64"}]


class Cfg:
    taker_fee_pct = 0.07
    clear_margin_pct = 0.4


class Core:
    buy_from = staticmethod(HyperCore.buy_from)

    def __init__(self):
        self.ok = True

    async def sides(self):
        return (BIDS, ASKS) if self.ok else None


class Markets:
    def __init__(self):
        self.sell_usdc, self.buy_hype = 4942.923919, 76.319341
        self.calls = []

    async def quote_elysium(self, tin, tout, raw, soft=False):
        self.calls.append((tin, tout, raw))
        if tin == KYBER_NATIVE and tout == USDC_ELYSIUM:
            return (int(self.sell_usdc * 1e6), 4) if self.sell_usdc else None
        if tin == USDC_ELYSIUM and tout == KYBER_NATIVE:
            return (int(self.buy_hype * 1e18), 4) if self.buy_hype else None
        raise AssertionError("unexpected pair")


class Store:
    def __init__(self):
        self.data = {}

    def get(self, f):
        return self.data.setdefault(f, {})

    def update(self, f, **kw):
        self.get(f).update(kw)


class Tg:
    def __init__(self):
        self.sent = []

    async def send(self, text, buttons=None):
        self.sent.append(text)
        return True


def make():
    pushes, tg, store, mk, core = [], Tg(), Store(), Markets(), Core()

    async def push(title, message, priority=None, url=None, url_title=None):
        pushes.append(title)
    from confirm import Confirm
    h = HypeScan(Cfg(), core, mk, store, tg, push)
    h._conf = Confirm(1)  # these tests check the alert logic one quote at a time; the 3-quote gate has test_confirm.py
    return h, core, mk, store, tg, pushes


async def main():
    h, core, mk, store, tg, pushes = make()
    s = await h.round(5000.0)
    # 5000$ buys 75.7553 HYPE (+0.07% fee = 5003.50), sold for 4942.92 on Elysium
    assert abs(s["pct"] - (-1.2107)) < 0.01, s
    assert mk.calls == [(KYBER_NATIVE, USDC_ELYSIUM, mk.calls[0][2])]          # one quote, HL -> Elysium only
    assert not tg.sent and not pushes and h.pct == 0.5 and h.rev_pct == 4.0      # 0.5% / -4% by default
    store.update("hype", pct=1.0)                                              # the steps below assume 1%
    text = "\n".join(h.lines())
    assert "HYPE спред · $5,000" in text and "-1.21%" in text and "Elysium →" not in text, text
    print(text)

    # 7k lap by default, net after route back and gas
    s7 = await h.round()
    assert s7["size"] == 7000.0 and abs(s7["net"] - (s7["out"] * (1 - 0.00028) - 0.6 - s7["cost"])) < 1e-6

    # fast mode: /maxpull, the pause shrinks on answers and doubles on refusals, never blank
    import hype as H
    assert h.always and h.fast                          # max pull is the default
    await h.maxpull("off")
    assert not h.fast
    await h.maxpull(None)
    assert h.always and h.fast and "Максимальний пул увімкнено" in tg.sent[-1]
    tg.sent.clear()
    calls = []
    orig_wait = asyncio.wait_for

    async def fake_wait(aw, timeout):
        calls.append(round(timeout, 3))
        aw.close()
        if len(calls) >= 6:
            stop.set()
        raise asyncio.TimeoutError
    stop = asyncio.Event()
    H.asyncio.wait_for = fake_wait
    seq = iter([4942.0, 4942.0, None, None, 4942.0, 4942.0, 4942.0])

    async def qe(tin, tout, raw, soft=False):
        v = next(seq, 4942.0)
        return (int(v * 1e6), 4) if v else None
    real_qe, mk.quote_elysium = mk.quote_elysium, qe
    await h.run(stop)
    H.asyncio.wait_for = orig_wait
    mk.quote_elysium = real_qe
    assert calls[0] < calls[1] - 0 or calls[0] == H.FAST_MIN_S, calls
    assert calls[2] > calls[1] and calls[3] > calls[2] and calls[4] < calls[3], calls   # refusals double, answers shrink
    assert min(calls) >= H.FAST_MIN_S and h.snap["sell_px"] > 0
    await h.maxpull("off")
    assert not h.fast
    store.update("hype", at=None, pushed_ts=None, rev_at=None, rev_pushed_ts=None)   # the 7k probe above hit the reverse alert
    pushes.clear(); tg.sent.clear()
    mk.sell_usdc = 4942.923919

    # crossing 1% pushes once, then again only after another +0.5%
    mk.sell_usdc = 5060.0                                   # +1.13%
    await h.round(5000.0)
    assert len(pushes) == 1 and "HYPE спред +1.13%" in pushes[0] and "USDC</b> на Elysium" in tg.sent[-1]
    await h.round(5000.0)
    assert len(pushes) == 1

    def hour_later():
        store.get("hype")["pushed_ts"] -= 3601
    # within the hour the group still gets every step, Pushover stays silent
    mk.sell_usdc = 5090.0                                   # +1.73%: escalation
    await h.round(5000.0)
    assert len(pushes) == 1 and len(tg.sent) == 2 and "без пуша" in tg.sent[-1]
    mk.sell_usdc = 5020.0                                   # +0.33% < 1 - 0.4: re-arm
    await h.round(5000.0)
    assert store.get("hype")["at"] is None
    mk.sell_usdc = 5060.0                                   # crosses again, still inside the hour
    await h.round(5000.0)
    assert len(pushes) == 1 and len(tg.sent) == 3
    hour_later()
    mk.sell_usdc = 5090.0                                   # next step after the hour: loud again
    await h.round(5000.0)
    assert len(pushes) == 2 and len(tg.sent) == 4 and "без пуша" not in tg.sent[-1]

    # a Kyber miss reuses Kyber's last price against the fresh book: no blank, no alert, no warning
    mk.sell_usdc = None
    before, sent0, p0 = dict(h.snap), len(tg.sent), len(pushes)
    s2 = await h.round(5000.0)
    assert s2 is not None and not s2["fresh"] and abs(s2["sell_px"] - before["sell_px"]) < 1e-9
    assert len(tg.sent) == sent0 and len(pushes) == p0 and "Kyber" not in "\n".join(h.lines())
    core.ok = False
    assert await h.round(5000.0) is None                    # no HL book: nothing to price
    core.ok, mk.sell_usdc = True, 5060.0

    # /hype 2 moves the threshold, /hype off silences, /hype shows
    assert await h.command("2") and h.pct == 2.0
    await h.round(5000.0)
    assert len(pushes) == 2
    assert await h.command("off") and h.pct is None
    mk.sell_usdc = 5200.0
    await h.round(5000.0)
    assert len(pushes) == 2
    assert await h.command("1") and h.pct == 1.0
    assert not await h.command(None) and "Алерт: пуш від <b>1.00%</b>" in tg.sent[-1]
    assert HYPE_RE.match("/hype").group(1) is None and HYPE_RE.match("/hype@bot 1.5%").group(1) == "1.5"
    assert HYPE_RE.match("/hype off").group(1) == "off" and not HYPE_RE.match("/hyperliquid")
    assert HYPE_RE.match("/hype rev 4").group(1) == "rev 4" and HYPE_RE.match("/hype rev off").group(1) == "rev off"

    # reverse: HYPE 4%+ cheaper on Elysium -> push to everyone and a group message, hourly mute
    p0, t0 = len(pushes), len(tg.sent)
    mk.sell_usdc = 4800.0                                   # -4.07%
    await h.round(5000.0)
    assert len(pushes) == p0 + 1 and "обернений спред -4.07%" in pushes[-1], pushes
    assert len(tg.sent) == t0 + 1 and "обернений спред -4.07%" in tg.sent[-1]
    await h.round(5000.0)                                   # same level: quiet
    assert len(pushes) == p0 + 1 and len(tg.sent) == t0 + 1
    mk.sell_usdc = 4740.0                                   # -5.27%: deeper by 1%+, message, push muted
    await h.round(5000.0)
    assert len(pushes) == p0 + 1 and len(tg.sent) == t0 + 2 and "без пуша" in tg.sent[-1]
    mk.sell_usdc = 4900.0                                   # -2.07% > -4 + 0.4: re-armed
    await h.round(5000.0)
    assert store.get("hype")["rev_at"] is None
    store.get("hype")["rev_pushed_ts"] -= 3601
    mk.sell_usdc = 4800.0
    await h.round(5000.0)
    assert len(pushes) == p0 + 2
    assert await h.command("rev 6") and h.rev_pct == 6.0
    assert await h.command("rev off") and h.rev_pct is None
    mk.sell_usdc = 4000.0
    await h.round(5000.0)
    assert len(pushes) == p0 + 2
    assert await h.command("rev 4") and h.rev_pct == 4.0

    # the pinned message carries the HYPE block under the KNTQ one
    class RT:
        go_spread_pct, spread_poll_seconds = 3.0, 10.0
    import time
    snap = {"spread": 0.42, "spread_ts": time.time(), "buy_px": 0.2583, "size": 5000.0,
            "sell_used": 5021.0, "qty": 19357.0}
    store.update("pin", size=5000.0)
    mk.sell_usdc = 5060.0
    await h.round(5000.0)
    pin = SpreadPin(None, store, tg, RT(), lambda: snap, h)
    text = await pin._render()
    assert "KNTQ спред" in text and "HYPE спред · $5,000" in text and "🟢 <b>+1.13%</b>" in text, text
    assert "Elysium → HL" not in text
    assert [b["text"] for b in pin._buttons()["inline_keyboard"][0]] == ["KNTQ Spot", "HYPE Spot", "Bridge"]
    print("---\n" + text + "\n\nhype ok")


asyncio.run(main())
