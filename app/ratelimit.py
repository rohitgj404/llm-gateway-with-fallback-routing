"""Distributed token bucket rate limiting on top of Redis.

The whole read-modify-write happens inside one Lua script, so concurrent
requests from the same team can never overdraw the bucket.

Bucket state is a Redis hash: ``tokens`` (float) and ``ts`` (epoch seconds of
the last refill). Tokens are returned as integers scaled by 1000 because Redis
Lua converts floats to integers when returning a table.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from redis.asyncio import Redis

TOKEN_BUCKET_LUA = """
local key = KEYS[1]
local rate = tonumber(ARGV[1])       -- tokens per second
local capacity = tonumber(ARGV[2])   -- burst size
local now = tonumber(ARGV[3])        -- caller clock, epoch seconds
local cost = tonumber(ARGV[4])       -- tokens this request consumes

local state = redis.call('HMGET', key, 'tokens', 'ts')
local tokens = tonumber(state[1])
local ts = tonumber(state[2])

if tokens == nil then
  tokens = capacity
  ts = now
end

-- Never let a clock going backwards mint tokens.
local elapsed = math.max(0, now - ts)
tokens = math.min(capacity, tokens + elapsed * rate)

local allowed = 0
local retry_after = 0
if tokens >= cost then
  tokens = tokens - cost
  allowed = 1
else
  retry_after = (cost - tokens) / rate
end

redis.call('HSET', key, 'tokens', tokens, 'ts', now)
redis.call('EXPIRE', key, math.ceil(capacity / rate) + 60)

return {allowed, math.floor(tokens * 1000), math.ceil(retry_after * 1000)}
"""


@dataclass(frozen=True)
class Decision:
    allowed: bool
    remaining: int
    limit: int
    retry_after_s: float


class TokenBucket:
    def __init__(self, redis: Redis, *, cost_per_request: int = 1) -> None:
        self._redis = redis
        self._script = redis.register_script(TOKEN_BUCKET_LUA)
        self._cost = cost_per_request

    async def consume(
        self,
        key: str,
        *,
        rate_per_second: float,
        capacity: int,
        now: float | None = None,
    ) -> Decision:
        clock = time.time() if now is None else now
        allowed, remaining_milli, retry_milli = await self._script(
            keys=[key],
            args=[rate_per_second, capacity, clock, self._cost],
            client=self._redis,
        )
        return Decision(
            allowed=bool(allowed),
            remaining=int(remaining_milli) // 1000,
            limit=int(capacity),
            retry_after_s=int(retry_milli) / 1000.0,
        )
