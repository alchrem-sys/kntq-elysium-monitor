"""Elysium -> HyperEVM withdrawal time: watch it and tell the group when it changes.

Elysium is an Arbitrum Orbit (BoLD) rollup that settles on HyperEVM. A
withdrawal through the canonical bridge can be executed once its assertion is
confirmed, and an assertion is confirmable `confirmPeriodBlocks` HyperEVM
blocks after it was posted. That number lives in the rollup contract:

    Bridge  0x503D572157113fAaaD4DbeD2647Bb10b949216B6   (Elysium's bridge on HyperEVM)
      .rollup() -> RollupProxy 0x508c173d...            (read live, not hard-coded)
         .confirmPeriodBlocks()   uint64, HyperEVM blocks   (86400 on 2026-11-30)
         .minimumAssertionPeriod() blocks between assertions (75)

HyperEVM blocks are ~1 s (measured, not assumed), so 86400 blocks ~ 23.6 h; a
withdrawal also waits for the next assertion, hence the ~24-25 h seen in
practice. The owner (an UpgradeExecutor) changes it with
setConfirmPeriodBlocks; reading the value once a minute catches that within a
minute. The rollup's implementation slot is watched too: an upgrade can change
the rules without touching the number.

/bridge shows the current value. A change goes to the group, how much faster
or slower, in hours and percent.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time

import httpx

log = logging.getLogger("bridge")

BRIDGE_RE = re.compile(r"^/bridge(?:@\S+)?\s*$", re.I)
RPC = "https://rpc.hyperliquid.xyz/evm"
ELYSIUM_BRIDGE = "0x503D572157113fAaaD4DbeD2647Bb10b949216B6"
SEL_ROLLUP = "0xcb23bcb5"             # rollup()
SEL_CONFIRM = "0x2e7acfa6"            # confirmPeriodBlocks()
SEL_MIN_ASSERT = "0x45e38b64"         # minimumAssertionPeriod()
IMPL_SLOT = "0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc"
POLL_S = 60.0
BLOCKTIME_EVERY_S = 3600.0
BLOCKTIME_SPAN = 3600                 # blocks to average the block time over
DEFAULT_BLOCK_S = 0.984


def hours(blocks: int, block_s: float) -> float:
    return blocks * block_s / 3600


def fmt_h(h: float) -> str:
    if h >= 48:
        return f"{h / 24:.1f} дн ({h:.1f} год)"
    if h >= 1:
        return f"{h:.1f} год"
    return f"{h * 60:.0f} хв"


class BridgeWatch:
    def __init__(self, store, tg, http: httpx.AsyncClient, push=None):
        self.store, self.tg, self.http, self.push = store, tg, http, push
        self.block_s = DEFAULT_BLOCK_S
        self._bt_ts = 0.0
        self.rollup: str | None = None
        self.calls = 0
        self.note = "ще не перевіряв"

    @property
    def rec(self) -> dict:
        return self.store.get("bridge")

    async def _rpc(self, method: str, params: list):
        self.calls += 1
        r = await self.http.post(RPC, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=10)
        j = r.json()
        if j.get("error"):
            raise RuntimeError(f"{method}: {j['error'].get('message')}")
        return j["result"]

    async def _call(self, to: str, data: str) -> str:
        return await self._rpc("eth_call", [{"to": to, "data": data}, "latest"])

    async def _block_time(self) -> None:
        if time.monotonic() - self._bt_ts < BLOCKTIME_EVERY_S:
            return
        top = int(await self._rpc("eth_blockNumber", []), 16)
        b1 = await self._rpc("eth_getBlockByNumber", [hex(top), False])
        b0 = await self._rpc("eth_getBlockByNumber", [hex(top - BLOCKTIME_SPAN), False])
        dt = int(b1["timestamp"], 16) - int(b0["timestamp"], 16)
        if dt > 0:
            self.block_s = dt / BLOCKTIME_SPAN
            self._bt_ts = time.monotonic()

    async def read(self) -> dict:
        rollup = "0x" + (await self._call(ELYSIUM_BRIDGE, SEL_ROLLUP))[-40:]
        confirm = int(await self._call(rollup, SEL_CONFIRM), 16)
        min_assert = int(await self._call(rollup, SEL_MIN_ASSERT), 16)
        impl = "0x" + (await self._rpc("eth_getStorageAt", [rollup, IMPL_SLOT, "latest"]))[-40:]
        await self._block_time()
        self.rollup = rollup
        return {"rollup": rollup.lower(), "confirm": confirm, "min_assert": min_assert, "impl": impl.lower(),
                "block_s": self.block_s, "ts": time.time()}

    async def step(self) -> None:
        now = await self.read()
        old = dict(self.rec)
        self.note = f"{now['confirm']} блоків ≈ {fmt_h(hours(now['confirm'], now['block_s']))}"
        if not old.get("confirm"):
            self.store.update("bridge", **now)
            await self.store.save_settings()
            log.info("bridge watch: first read %s blocks (%.1f h), rollup %s", now["confirm"],
                     hours(now["confirm"], now["block_s"]), now["rollup"])
            return
        msgs = []
        if now["confirm"] != old["confirm"]:
            msgs.append(self._change_text(old["confirm"], now["confirm"], now["block_s"]))
        if now["rollup"] != old.get("rollup"):
            msgs.append(f"⚠️ У бриджа Елізіума новий контракт роллапа: <code>{now['rollup']}</code> "
                        f"(був <code>{old.get('rollup')}</code>).")
        elif now["impl"] != old.get("impl"):
            msgs.append(f"⚠️ Роллап Елізіума оновили (нова імплементація <code>{now['impl']}</code>). "
                        f"Правила виводу могли змінитись, слідкую.")
        if now["min_assert"] != old.get("min_assert"):
            msgs.append(f"ℹ️ Мінімальний інтервал між асершенами: {old.get('min_assert')} → {now['min_assert']} блоків.")
        self.store.update("bridge", **now)
        if msgs:
            await self.store.save_settings()
            text = "\n\n".join(msgs)
            log.info("bridge change: %s", text.replace("\n", " | "))
            await self.tg.send(text)
            if self.push is not None and now["confirm"] != old["confirm"]:
                try:
                    h0, h1 = hours(old["confirm"], now["block_s"]), hours(now["confirm"], now["block_s"])
                    await self.push(f"Бридж Елізіума: {fmt_h(h0)} → {fmt_h(h1)}",
                                    re.sub(r"<[^>]+>", "", msgs[0]))
                except Exception as exc:  # noqa: BLE001
                    log.warning("bridge push failed: %s", exc)

    @staticmethod
    def _change_text(b0: int, b1: int, block_s: float) -> str:
        h0, h1 = hours(b0, block_s), hours(b1, block_s)
        diff = h0 - h1
        pct = (1 - b1 / b0) * 100 if b0 else 0
        if b1 < b0:
            head = (f"🚀 <b>Бридж Елізіума → HyperEVM пришвидшили на {fmt_h(diff)}</b> ({pct:.0f}% швидше)\n"
                    f"Було {fmt_h(h0)}, тепер {fmt_h(h1)}")
        else:
            head = (f"🐢 <b>Бридж Елізіума → HyperEVM сповільнили на {fmt_h(-diff)}</b> ({-pct:.0f}% довше)\n"
                    f"Було {fmt_h(h0)}, тепер {fmt_h(h1)}")
        return (head + f"\nconfirmPeriodBlocks: {b0:,} → {b1:,} блоків HyperEVM (блок ≈ {block_s:.2f} с). "
                f"Плюс чекання наступного асершена, тож реально трохи довше.")

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.step()
            except Exception as exc:  # noqa: BLE001 - a bad read is retried next minute
                self.note = f"помилка читання: {type(exc).__name__}"
                log.warning("bridge watch read failed: %s", exc)
            try:
                await asyncio.wait_for(stop.wait(), timeout=POLL_S)
            except asyncio.TimeoutError:
                pass

    async def command(self) -> None:
        r = self.rec
        if not r.get("confirm"):
            await self.tg.send("⏳ Час бриджу ще не прочитав, спробуй за хвилину.")
            return
        h = hours(r["confirm"], r.get("block_s") or self.block_s)
        await self.tg.send(f"🌉 <b>Вивід Елізіум → HyperEVM</b> (канонічний бридж): ≈ <b>{fmt_h(h)}</b>\n"
                           f"confirmPeriodBlocks = {r['confirm']:,} блоків HyperEVM, блок ≈ "
                           f"{(r.get('block_s') or self.block_s):.2f} с; асершени не частіше ніж раз на "
                           f"{r.get('min_assert')} блоків, тож реально ~{fmt_h(h + 1)}\n"
                           f"Роллап <code>{r.get('rollup')}</code> · перевіряю щохвилини, при зміні напишу сюди.")
