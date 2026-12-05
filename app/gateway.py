"""Failover routing across route targets.

A route ("smart", "fast", ...) is an ordered list of provider/model targets.
The router walks the list until a target answers successfully. Failures that
are worth retrying (429, 5xx, timeouts, connection errors) fall through to the
next target; client errors such as a malformed request do not, because every
target would fail the same way.
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.config import GatewayConfig, RouteTarget
from app.metrics import PROVIDER_ATTEMPTS, PROVIDER_LATENCY
from app.providers.base import Attempt
from app.providers.openai import (
    OpenAIProvider,
    ProviderHTTPError,
    ProviderTransportError,
)

logger = logging.getLogger(__name__)

#: Statuses where a different model/provider may well succeed.
RETRYABLE_STATUS = frozenset({408, 409, 425, 429, 500, 502, 503, 504, 529})


class UnknownRoute(Exception):
    def __init__(self, route: str, available: list[str]) -> None:
        super().__init__(f"unknown route {route!r}")
        self.route = route
        self.available = available


class AllProvidersFailed(Exception):
    def __init__(self, route: str, attempts: list[Attempt]) -> None:
        super().__init__(f"all targets for route {route!r} failed")
        self.route = route
        self.attempts = attempts

    @property
    def status_code(self) -> int:
        """Surface the upstream status when every attempt agreed, else 502."""
        statuses = {attempt.status_code for attempt in self.attempts}
        if len(statuses) == 1:
            status = statuses.pop()
            if status and status in (429, 503):
                return status
        return 502


@dataclass
class Completion:
    body: dict[str, Any]
    target: RouteTarget
    attempts: list[Attempt] = field(default_factory=list)


@dataclass
class StreamHandle:
    response: httpx.Response
    target: RouteTarget
    attempts: list[Attempt] = field(default_factory=list)

    async def aclose(self) -> None:
        await self.response.aclose()


class GatewayRouter:
    def __init__(self, config: GatewayConfig, providers: dict[str, OpenAIProvider]) -> None:
        self.config = config
        self.providers = providers

    def targets(self, route: str) -> list[RouteTarget]:
        if route not in self.config.routes:
            raise UnknownRoute(route, sorted(self.config.routes))
        return self.config.routes[route]

    def _record(self, target: RouteTarget, outcome: str, started: float) -> None:
        PROVIDER_ATTEMPTS.labels(
            provider=target.provider, model=target.model, outcome=outcome
        ).inc()
        PROVIDER_LATENCY.labels(provider=target.provider, model=target.model).observe(
            time.perf_counter() - started
        )

    def _should_retry(self, attempt: Attempt) -> bool:
        if attempt.status_code is None:
            return True  # transport failure
        return attempt.status_code in RETRYABLE_STATUS

    @staticmethod
    def _outcome(exc: Exception) -> str:
        if isinstance(exc, ProviderHTTPError):
            return f"http_{exc.status_code}"
        if isinstance(exc, ProviderTransportError):
            return "timeout" if exc.timeout else "transport"
        return "error"

    async def complete(
        self,
        *,
        route: str,
        payload: dict[str, Any],
        request_id: str,
    ) -> Completion:
        targets = self.targets(route)
        attempts: list[Attempt] = []

        for target in targets:
            provider = self.providers[target.provider]
            started = time.perf_counter()
            try:
                body = await provider.chat(target, payload, request_id=request_id)
            except (ProviderHTTPError, ProviderTransportError) as exc:
                elapsed = time.perf_counter() - started
                status = exc.status_code if isinstance(exc, ProviderHTTPError) else None
                attempts.append(
                    Attempt(
                        provider=target.provider,
                        model=target.model,
                        status_code=status,
                        error=self._outcome(exc),
                        latency_s=round(elapsed, 4),
                    )
                )
                self._record(target, self._outcome(exc), started)
                logger.warning(
                    "route=%s provider=%s model=%s failed outcome=%s",
                    route,
                    target.provider,
                    target.model,
                    self._outcome(exc),
                )
                if not self._should_retry(attempts[-1]):
                    raise AllProvidersFailed(route, attempts) from exc
                continue

            elapsed = time.perf_counter() - started
            attempts.append(
                Attempt(
                    provider=target.provider,
                    model=target.model,
                    status_code=200,
                    error=None,
                    latency_s=round(elapsed, 4),
                )
            )
            self._record(target, "success", started)
            return Completion(body=body, target=target, attempts=attempts)

        raise AllProvidersFailed(route, attempts)

    async def stream(
        self,
        *,
        route: str,
        payload: dict[str, Any],
        request_id: str,
    ) -> StreamHandle:
        """Open a stream, failing over only before the first byte is sent."""
        targets = self.targets(route)
        attempts: list[Attempt] = []
        stream_payload = {
            **payload,
            "stream": True,
            "stream_options": {"include_usage": True},
        }

        for target in targets:
            provider = self.providers[target.provider]
            started = time.perf_counter()
            try:
                response = await provider.open_stream(
                    target, stream_payload, request_id=request_id
                )
            except (ProviderHTTPError, ProviderTransportError) as exc:
                elapsed = time.perf_counter() - started
                status = exc.status_code if isinstance(exc, ProviderHTTPError) else None
                attempts.append(
                    Attempt(
                        provider=target.provider,
                        model=target.model,
                        status_code=status,
                        error=self._outcome(exc),
                        latency_s=round(elapsed, 4),
                    )
                )
                self._record(target, self._outcome(exc), started)
                logger.warning(
                    "stream route=%s provider=%s model=%s failed outcome=%s",
                    route,
                    target.provider,
                    target.model,
                    self._outcome(exc),
                )
                if not self._should_retry(attempts[-1]):
                    raise AllProvidersFailed(route, attempts) from exc
                continue

            elapsed = time.perf_counter() - started
            attempts.append(
                Attempt(
                    provider=target.provider,
                    model=target.model,
                    status_code=200,
                    error=None,
                    latency_s=round(elapsed, 4),
                )
            )
            self._record(target, "success", started)
            return StreamHandle(response=response, target=target, attempts=attempts)

        raise AllProvidersFailed(route, attempts)


async def sse_lines(response: httpx.Response) -> AsyncIterator[str]:
    """Yield raw SSE data lines from a streamed OpenAI response."""
    async for line in response.aiter_lines():
        if line:
            yield line
