"""Unit tests for app.ratelimit.TokenBucket using a fake clock."""

from app import ratelimit
from app.ratelimit import TokenBucket


def test_token_bucket_burst_block_and_refill(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(ratelimit.time, "monotonic", lambda: now[0])

    bucket = TokenBucket(rate=5.0, capacity=10)
    # Burst of 10 allowed
    assert all(bucket.allow() for _ in range(10))
    # 11th immediately blocked
    assert bucket.allow() is False

    # Advance fake clock by 0.2s -> 0.2 * 5.0 = 1.0 token refilled
    now[0] += 0.2
    assert bucket.allow() is True
    assert bucket.allow() is False
