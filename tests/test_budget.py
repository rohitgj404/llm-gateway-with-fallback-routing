import pytest

pytest.importorskip("fakeredis")

from fakeredis import FakeAsyncRedis  # noqa: E402

from app.budget import BudgetTracker, month_key  # noqa: E402


async def test_spend_accumulates_and_remaining_shrinks():
    redis = FakeAsyncRedis()
    tracker = BudgetTracker(redis)

    assert (await tracker.status("alpha", 10.0)).spent_usd == 0.0

    await tracker.record("alpha", 1.25)
    await tracker.record("alpha", 0.75)

    status = await tracker.status("alpha", 10.0)
    assert status.spent_usd == pytest.approx(2.0)
    assert status.remaining_usd == pytest.approx(8.0)
    assert status.exhausted is False


async def test_budget_is_exhausted_after_limit():
    tracker = BudgetTracker(FakeAsyncRedis())
    await tracker.record("beta", 3.5)
    status = await tracker.status("beta", 3.0)
    assert status.exhausted is True
    assert status.remaining_usd == 0.0


async def test_teams_do_not_share_counters():
    redis = FakeAsyncRedis()
    tracker = BudgetTracker(redis)
    await tracker.record("alpha", 5.0)
    assert await tracker.spent("beta") == 0.0


async def test_counter_expires():
    redis = FakeAsyncRedis()
    tracker = BudgetTracker(redis)
    await tracker.record("alpha", 1.0)
    ttl = await redis.ttl(month_key("alpha"))
    assert ttl > 0


async def test_zero_cost_is_a_noop():
    redis = FakeAsyncRedis()
    tracker = BudgetTracker(redis)
    await tracker.record("alpha", 0.0)
    assert await tracker.spent("alpha") == 0.0
