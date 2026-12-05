"""Per-team monthly budget accounting.

Spend lives in Redis as a float counter keyed by calendar month:
``budget:<team>:<YYYY-MM>``. The counter expires well after the month rolls
over, so nothing has to be cleaned up by hand.

The check is a plain read: a request is admitted while the team still has
budget left, and the actual cost is added once the provider reports token
usage. A request that overruns the budget shows up on the next one, which is
the usual trade-off for keeping the hot path to a single Redis round trip.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import UTC, datetime

from redis.asyncio import Redis

COUNTER_TTL_SECONDS = 60 * 60 * 24 * 40


@dataclass(frozen=True)
class BudgetStatus:
    team: str
    limit_usd: float
    spent_usd: float
    remaining_usd: float
    resets_at: str

    @property
    def exhausted(self) -> bool:
        return self.remaining_usd <= 0


def month_key(team: str, now: datetime | None = None) -> str:
    current = now or datetime.now(UTC)
    return f"budget:{team}:{current:%Y-%m}"


def month_reset_iso(now: datetime | None = None) -> str:
    current = now or datetime.now(UTC)
    year = current.year + (1 if current.month == 12 else 0)
    month = 1 if current.month == 12 else current.month + 1
    return datetime(year, month, 1, tzinfo=UTC).isoformat()


class BudgetTracker:
    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    async def spent(self, team: str) -> float:
        raw = await self._redis.get(month_key(team))
        return float(raw or 0.0)

    async def status(self, team: str, limit_usd: float) -> BudgetStatus:
        spent = await self.spent(team)
        return BudgetStatus(
            team=team,
            limit_usd=limit_usd,
            spent_usd=round(spent, 6),
            remaining_usd=round(max(0.0, limit_usd - spent), 6),
            resets_at=month_reset_iso(),
        )

    async def record(self, team: str, usd: float) -> None:
        if usd <= 0:
            return
        key = month_key(team)
        async with self._redis.pipeline(transaction=False) as pipe:
            pipe.incrbyfloat(key, usd)
            pipe.expire(key, COUNTER_TTL_SECONDS)
            await pipe.execute()


def days_in_month(now: datetime | None = None) -> int:
    current = now or datetime.now(UTC)
    return calendar.monthrange(current.year, current.month)[1]
