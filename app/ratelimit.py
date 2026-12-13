"""Token bucket rate limiter for NetChat (Phase 6B-2).

Allows short bursts up to `capacity` messages while limiting sustained
throughput to `rate` messages per second.
"""

import threading
import time

from app.config import RATE_BURST, RATE_LIMIT_PER_SEC


class TokenBucket:
    """Thread-safe token bucket for per-client flow control."""

    def __init__(
        self,
        rate: float = RATE_LIMIT_PER_SEC,
        capacity: int = RATE_BURST,
    ) -> None:
        self.rate = float(rate)
        self.capacity = float(capacity)
        self.tokens = float(capacity)
        self.last_refill = time.monotonic()
        self._lock = threading.Lock()

    def allow(self, rate: float | None = None, capacity: int | None = None) -> bool:
        """Consume one token if available, returning True if allowed."""
        now = time.monotonic()
        with self._lock:
            if rate is not None:
                self.rate = float(rate)
            if capacity is not None:
                self.capacity = float(capacity)
                if self.tokens > self.capacity:
                    self.tokens = self.capacity
            elapsed = max(0.0, now - self.last_refill)
            self.last_refill = now
            self.tokens = min(self.capacity, self.tokens + elapsed * self.rate)
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return True
            return False
