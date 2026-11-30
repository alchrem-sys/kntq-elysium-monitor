"""Watch for a public RPC of Zero [EVM Zone] (LayerZero's chain, chain id / eid 33002).

On 2026-12-01 there is none: LayerZero's metadata lists no RPC for "zerointerop",
Chainlist has an empty RPC table, rudolph.zero.layerzero.network answers 403 and the
explorer sits behind a login. Every few minutes this checks:

  1. LayerZero metadata (metadata.layerzero-api.com) rpcs of zerointerop (every 15 min, big file)
  2. chainid.network/chains.json entry for 33002 (every 15 min)
  3. a few likely URLs directly (every 3 min)

A URL counts only if it answers eth_chainId = 0x80ea to an unauthenticated POST. The
first time a URL starts working the group gets a message and everyone gets a Pushover
push, once per URL. /zerorpc shows the state.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time

import httpx

log = logging.getLogger("zerorpc")

ZERORPC_RE = re.compile(r"^/zerorpc(?:@\S+)?\s*$", re.I)

CHAIN_ID = 33002
CHAIN_HEX = "0x80ea"
METADATA_URL = "https://metadata.layerzero-api.com/v1/metadata"
METADATA_KEY = "zerointerop"
CHAINS_URL = "https://chainid.network/chains.json"
GUESSES = (
    "https://rudolph.zero.layerzero.network",
    "https://rpc.zero.layerzero.network",
    "https://rpc.evm.zero.layerzero.network",
    "https://evm.zero.layerzero.network",
    "https://mainnet.zero.layerzero.network",
    "https://zero.layerzero.network/rpc",
)
PROBE_S = 180.0
LISTS_S = 900.0
EXPLORER = "https://explorer.evm.zero.layerzero.network"


class ZeroRpcWatch:
    def __init__(self, store, tg, http: httpx.AsyncClient, push=None):
        self.store, self.tg, self.http, self.push = store, tg, http, push
        self.listed: set[str] = set()       # URLs seen in metadata / chainlist
        self.last_check = 0.0
        self._lists_at: float | None = None
        self.note = ""

    @property
    def rec(self) -> dict:
        return self.store.get("zerorpc")

    @property
    def found(self) -> list[str]:
        return list(self.rec.get("found") or [])

    async def probe(self, url: str) -> bool:
        try:
            r = await self.http.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": []},
                                     timeout=10)
            if r.status_code != 200:
                return False
            return str(r.json().get("result", "")).lower() == CHAIN_HEX
        except (httpx.HTTPError, ValueError, AttributeError):
            return False

    async def _lists(self) -> None:
        urls: set[str] = set()
        try:
            r = await self.http.get(METADATA_URL, timeout=60)
            if r.is_success:
                meta = r.json().get(METADATA_KEY) or {}
                urls |= {x.get("url") for x in meta.get("rpcs") or [] if x.get("url")}
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("LayerZero metadata read failed: %s", exc)
        try:
            r = await self.http.get(CHAINS_URL, timeout=60)
            if r.is_success:
                for c in r.json():
                    if c.get("chainId") == CHAIN_ID:
                        urls |= {u for u in c.get("rpc") or [] if u.startswith("http") and "${" not in u}
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("chainlist read failed: %s", exc)
        if urls - self.listed:
            log.info("zero rpc candidates from lists: %s", sorted(urls))
        self.listed |= urls

    async def step(self) -> None:
        now = time.monotonic()
        if self._lists_at is None or now - self._lists_at >= LISTS_S:
            self._lists_at = now
            await self._lists()
        cands = list(dict.fromkeys([*sorted(self.listed), *GUESSES]))
        ok = [u for u, good in zip(cands, await asyncio.gather(*(self.probe(u) for u in cands))) if good]
        self.last_check = time.time()
        new = [u for u in ok if u not in self.found]
        if new:
            self.store.update("zerorpc", found=self.found + new)
            await self.store.save_settings()
            lines = "\n".join(f"<code>{u}</code>" for u in new)
            await self.tg.send("🟢 <b>У Zero з'явився публічний RPC</b>\n"
                               f"{lines}\n"
                               f"Мережа: Zero · chain id <b>{CHAIN_ID}</b> · символ ZRO (18)\n"
                               f"Експлорер: {EXPLORER}")
            if self.push is not None:
                await self.push(f"Zero RPC відкрили: {new[0]}",
                                f"chain id {CHAIN_ID}, ZRO. Можна додавати мережу в гаманець.",
                                url=new[0], url_title="RPC Zero")
            log.info("zero public rpc found: %s", new)
        self.note = f"живих: {len(ok)}" if ok else "публічного RPC нема"

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.step()
            except Exception as exc:  # noqa: BLE001 - retried next round
                self.note = f"помилка перевірки: {type(exc).__name__}"
                log.warning("zero rpc watch failed: %s", exc)
            try:
                await asyncio.wait_for(stop.wait(), timeout=PROBE_S)
            except asyncio.TimeoutError:
                pass

    async def command(self) -> None:
        found = self.found
        when = time.strftime("%H:%M", time.localtime(self.last_check)) if self.last_check else "ще не перевіряв"
        if found:
            head = "🟢 <b>Публічний RPC Zero є:</b>\n" + "\n".join(f"<code>{u}</code>" for u in found)
        else:
            head = "⏳ Публічного RPC у Zero поки нема."
        await self.tg.send(f"{head}\nChain id {CHAIN_ID} · ZRO · перевіряю кожні {PROBE_S / 60:.0f} хв "
                           f"(метадані LayerZero, Chainlist і {len(GUESSES)} ймовірних адрес) · остання: {when}")
