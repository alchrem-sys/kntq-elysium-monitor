"""Elysium sell side: KyberSwap quotes, behind one shared rate gate."""
from __future__ import annotations

import asyncio
import logging
import random
import re
import time

import httpx

from config import Config

log = logging.getLogger("markets")

KYBER_BASE = "https://aggregator-api.kyberswap.com/elysium/api/v1"
KYBER_HYPEREVM = "https://aggregator-api.kyberswap.com/hyperevm/api/v1"
KYBER_HEADERS = {"x-client-id": "kntq-elysium-monitor"}
# Every Kyber call in the service goes through one gate: at most one request
# per KYBER_MIN_GAP_S, and after a 429 nobody calls Kyber until the cooldown
# ends (retrying into a 429 only extends the ban).
KYBER_MIN_GAP_S = 1.2
KYBER_MAX_GAP_S = 6.0      # the gap widens on 429s up to this, and narrows back on successes
KYBER_COOLDOWN_S = (5.0, 60.0)
KYBER_PRESSURE_GAP_S = 2.0  # above this, secondary scans (MONTRA, LIQUIDV) slow right down


async def _backoff(attempt: int) -> None:
    delay = min(2.0 ** attempt, 10.0)
    await asyncio.sleep(delay + random.uniform(0, 0.4 * delay))


class Markets:
    def __init__(self, cfg: Config, http: httpx.AsyncClient):
        self.cfg = cfg
        self.http = http
        self.kyber_requests = 0
        self._kyber_lock = asyncio.Lock()
        self._kyber_next = 0.0
        self._kyber_cool_until = 0.0
        self._kyber_cooldown = KYBER_COOLDOWN_S[0]
        self.kyber_429 = 0
        self.kyber_gap = KYBER_MIN_GAP_S    # adaptive: whatever rate Kyber currently tolerates
        self.kyber_http: httpx.AsyncClient | None = None   # set when KYBER_PROXY_URL is configured
        self.proxy_fail = 0
        self.proxy_note = ""
        self._proxy_streak = 0
        self._proxy_skip_until = 0.0
        self._429_logged = 0.0

    @property
    def kyber_pressure(self) -> bool:
        """Kyber is pushing back: callers that are not the main KNTQ/HYPE quote should back off."""
        return self.kyber_gap > KYBER_PRESSURE_GAP_S or time.monotonic() < self._kyber_cool_until

    def _on_429(self, r: httpx.Response) -> None:
        self.kyber_429 += 1
        self.kyber_gap = min(self.kyber_gap * 1.5, KYBER_MAX_GAP_S)
        now = time.monotonic()
        if now - self._429_logged > 600:      # what Kyber says about the limit, every 10 min at most
            self._429_logged = now
            hdr = {k: v for k, v in r.headers.items()
                   if "limit" in k.lower() or "retry" in k.lower() or k.lower().startswith("x-")}
            log.warning("Kyber 429 (gap now %.1fs) headers=%s body=%s", self.kyber_gap, hdr, r.text[:160])

    async def _kyber_get(self, params: dict, soft: bool = False,
                         base: str = KYBER_BASE) -> httpx.Response | None:
        """Rate-gated Kyber GET. None while cooling down after a 429.

        `soft` marks a secondary quote (HYPE): its 429 costs one short pause and
        does not lengthen the cooldown the KNTQ quote has to wait out."""
        async with self._kyber_lock:
            now = time.monotonic()
            if now < self._kyber_cool_until:
                return None
            if now < self._kyber_next:
                await asyncio.sleep(self._kyber_next - now)
            self._kyber_next = time.monotonic() + self.kyber_gap
            self.kyber_requests += 1
            r = await self._get(f"{base}/routes", params)
            if r.status_code == 429 and soft:
                self._on_429(r)
                self._kyber_cool_until = time.monotonic() + KYBER_COOLDOWN_S[0]
                return None
            if r.status_code == 429:
                self._on_429(r)
                self._kyber_cool_until = time.monotonic() + self._kyber_cooldown
                log.warning("Kyber 429: cooling down %.0fs", self._kyber_cooldown)
                self._kyber_cooldown = min(self._kyber_cooldown * 2, KYBER_COOLDOWN_S[1])
                return None
            if r.is_success:
                self._kyber_cooldown = KYBER_COOLDOWN_S[0]
                self.kyber_gap = max(KYBER_MIN_GAP_S, self.kyber_gap * 0.97)
            return r

    async def _get(self, url: str, params: dict) -> httpx.Response:
        """Through the proxy when one is set; a proxy failure falls back to direct for that call.
        After 5 failures in a row the proxy is skipped for 10 minutes, then tried again."""
        if self.kyber_http is not None and time.monotonic() >= self._proxy_skip_until:
            try:
                r = await self.kyber_http.get(url, params=params, headers=KYBER_HEADERS)
                if r.status_code in (407, 502, 503) and "kyberswap" not in r.text[:400].lower():
                    raise httpx.ProxyError(f"proxy answered {r.status_code}")
                self._proxy_streak = 0
                return r
            except (httpx.ProxyError, httpx.ConnectError, httpx.ConnectTimeout) as exc:
                self.proxy_fail += 1
                self._proxy_streak += 1
                # the reason only, never the URL: it carries the proxy password
                why = re.sub(r"[a-z]+://\S*@\S+", "<proxy>", str(exc))[:120]
                self.proxy_note = f"{type(exc).__name__}: {why}"
                if self._proxy_streak >= 5:
                    self._proxy_skip_until = time.monotonic() + 600
                    log.warning("Kyber proxy failed 5x in a row (%s); direct for 10 min", self.proxy_note)
                elif self.proxy_fail <= 3:
                    log.warning("Kyber proxy failed (%s); this call goes direct", self.proxy_note)
        return await self.http.get(url, params=params, headers=KYBER_HEADERS)

    # ---------- Elysium sell side ----------

    async def quote_elysium(self, token_in: str, token_out: str,
                            raw_amount: str, soft: bool = False,
                            base: str = KYBER_BASE) -> tuple[int, int] | None:
        """Raw Kyber quote on Elysium. Returns (amount_out_raw, hops)."""
        params = {"tokenIn": token_in, "tokenOut": token_out,
                  "amountIn": raw_amount, "gasInclude": "true"}
        for attempt in range(1 if soft else 3):
            try:
                r = await self._kyber_get(params, soft, base)
                if r is None:
                    return None  # cooling down after a 429
                if r.is_success:
                    s = (r.json().get("data") or {}).get("routeSummary") or {}
                    if not s.get("amountOut"):
                        return None
                    return int(s["amountOut"]), len(s.get("route") or [])
                log.warning("Kyber %s: %s", r.status_code, r.text[:140])
            except httpx.HTTPError as exc:
                log.warning("Kyber transport error (%s), attempt %d", exc, attempt + 1)
            await _backoff(attempt)
        return None

    async def quote_hyperevm(self, token_in: str, token_out: str,
                             raw_amount: str) -> tuple[int, int] | None:
        """Kyber quote on HyperEVM, through the same rate gate; a 429 here is soft."""
        return await self.quote_elysium(token_in, token_out, raw_amount, soft=True, base=KYBER_HYPEREVM)
