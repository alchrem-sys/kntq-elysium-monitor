"""Anti-spam gate for spread alerts: a threshold counts only after it held for
CONFIRM_TICKS consecutive quotes in a row (owner's rule, 2026-11-30).

Each alert keeps a Confirm, adds every fresh spread to it, and checks the
threshold against low() (forward alerts: the weakest of the last N spreads) or
high() (reverse alerts, where the spread has to stay below a negative level).
Until N quotes are in, both return None and nothing fires.
"""
from __future__ import annotations

from collections import deque

CONFIRM_TICKS = 3


class Confirm:
    def __init__(self, n: int = CONFIRM_TICKS):
        self.hist: deque[float] = deque(maxlen=n)

    def add(self, v: float) -> None:
        self.hist.append(float(v))

    def reset(self) -> None:
        self.hist.clear()

    def low(self) -> float | None:
        return min(self.hist) if len(self.hist) == self.hist.maxlen else None

    def high(self) -> float | None:
        return max(self.hist) if len(self.hist) == self.hist.maxlen else None
