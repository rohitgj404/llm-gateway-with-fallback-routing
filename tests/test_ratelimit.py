import pytest

pytest.importorskip("fakeredis")

from fakeredis import FakeAsyncRedis  # noqa: E402

from app.ratelimit import TokenBucket  # noqa: E402


async def test_bucket_allows_burst_then_denies():
    redis = FakeAsyncRedis()
    bucket = TokenBucket(redis)

    for _ in range(2):
        decision = await bucket.consume("rl:test", rate_per_second=1, capacity=2, now=1000)
        assert decision.allowed is True

    decision = await bucket.consume("rl:test", rate_per_second=1, capacity=2, now=1000)
    assert decision.allowed is False
    assert decision.remaining == 0
    assert decision.retry_after_s == pytest.approx(1.0, abs=0.01)


async def test_bucket_refills_over_time():
    redis = FakeAsyncRedis()
    bucket = TokenBucket(redis)

    assert (await bucket.consume("rl:test", rate_per_second=1, capacity=2, now=0)).allowed
    assert (await bucket.consume("rl:test", rate_per_second=1, capacity=2, now=0)).allowed
    assert not (await bucket.consume("rl:test", rate_per_second=1, capacity=2, now=0)).allowed

    # One second later exactly one token is back.
    assert (await bucket.consume("rl:test", rate_per_second=1, capacity=2, now=1)).allowed
    assert not (await bucket.consume("rl:test", rate_per_second=1, capacity=2, now=1)).allowed


async def test_bucket_never_exceeds_capacity():
    redis = FakeAsyncRedis()
    bucket = TokenBucket(redis)

    # A long idle period must not accumulate more than the burst size.
    for _ in range(3):
        decision = await bucket.consume("rl:test", rate_per_second=1, capacity=3, now=10_000)
        assert decision.allowed
    assert not (await bucket.consume("rl:test", rate_per_second=1, capacity=3, now=10_000)).allowed


async def test_buckets_are_isolated_per_key():
    redis = FakeAsyncRedis()
    bucket = TokenBucket(redis)

    assert (await bucket.consume("rl:a", rate_per_second=1, capacity=1, now=0)).allowed
    assert not (await bucket.consume("rl:a", rate_per_second=1, capacity=1, now=0)).allowed
    assert (await bucket.consume("rl:b", rate_per_second=1, capacity=1, now=0)).allowed
