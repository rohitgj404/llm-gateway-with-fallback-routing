"""LLM Gateway: an OpenAI-compatible proxy with budgets, rate limits and failover."""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from redis.asyncio import Redis

from app.auth import TeamRegistry
from app.budget import BudgetTracker
from app.config import GatewayConfig, TeamConfig, load_config
from app.gateway import AllProvidersFailed, GatewayRouter, UnknownRoute
from app.metrics import (
    BUDGET_REJECTIONS,
    BUDGET_REMAINING,
    COST,
    INFLIGHT,
    RATELIMIT_REJECTIONS,
    REQUEST_DURATION,
    REQUESTS,
    TOKENS,
)
from app.pricing import compute_cost, usage_tokens
from app.providers.openai import OpenAIProvider
from app.ratelimit import TokenBucket
from app.schemas import ChatCompletionRequest, error_response
from app.settings import Settings

logger = logging.getLogger("gateway")


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )


def build_providers(config: GatewayConfig, settings: Settings) -> dict[str, OpenAIProvider]:
    providers: dict[str, OpenAIProvider] = {}
    for name, provider_config in config.providers.items():
        resolved = provider_config
        if settings.openai_base_url:
            resolved = provider_config.model_copy(
                update={"base_url": settings.openai_base_url}
            )
        api_key = os.getenv(provider_config.api_key_env, "")
        if not api_key:
            logger.warning(
                "provider %s has no API key (%s); calls will fail upstream",
                name,
                provider_config.api_key_env,
            )
        providers[name] = OpenAIProvider(resolved, api_key=api_key)
    return providers


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = Settings.from_env()
    _configure_logging(settings.log_level)
    config = load_config(settings.config_path)
    redis = Redis.from_url(settings.redis_url, decode_responses=True)
    providers = build_providers(config, settings)

    app.state.settings = settings
    app.state.config = config
    app.state.redis = redis
    app.state.teams = TeamRegistry(config.teams)
    app.state.rate_limiter = TokenBucket(redis)
    app.state.budget = BudgetTracker(redis)
    app.state.gateway = GatewayRouter(config, providers)

    logger.info(
        "gateway ready: %d routes, %d teams, redis=%s",
        len(config.routes),
        len(config.teams),
        settings.redis_url,
    )
    try:
        yield
    finally:
        await redis.aclose()
        for provider in providers.values():
            await provider.aclose()


app = FastAPI(
    title="LLM Gateway",
    version="1.0.0",
    summary="OpenAI-compatible proxy with per-team budgets, token bucket limits and failover.",
    lifespan=lifespan,
)


class ApiError(HTTPException):
    """An HTTP error with a stable machine-readable code."""

    def __init__(self, status_code: int, message: str, code: str) -> None:
        super().__init__(status_code=status_code, detail=message)
        self.code = code


@app.exception_handler(HTTPException)
async def http_exception_handler(_: Request, exc: HTTPException) -> JSONResponse:
    """Render FastAPI errors in the OpenAI error envelope."""
    code = getattr(exc, "code", None) or f"http_{exc.status_code}"
    return error_response(
        exc.status_code,
        str(exc.detail),
        code=code,
        error_type="invalid_request_error",
    )


async def current_team(request: Request) -> TeamConfig:
    registry: TeamRegistry = request.app.state.teams
    team = registry.resolve(request.headers.get("authorization"))
    if team is None:
        raise ApiError(
            status_code=401,
            message="Missing or invalid API key. Send 'Authorization: Bearer <team key>'.",
            code="invalid_api_key",
        )
    return team


def _record_usage(
    config: GatewayConfig,
    *,
    team: str,
    model: str,
    usage: dict[str, Any] | None,
) -> tuple[int, int, float]:
    prompt_tokens, completion_tokens = usage_tokens(usage)
    cost = compute_cost(config.pricing.get(model), prompt_tokens, completion_tokens)
    if prompt_tokens:
        TOKENS.labels(team=team, model=model, kind="input").inc(prompt_tokens)
    if completion_tokens:
        TOKENS.labels(team=team, model=model, kind="output").inc(completion_tokens)
    if cost:
        COST.labels(team=team, model=model).inc(cost)
    return prompt_tokens, completion_tokens, cost


def _gateway_headers(request_id: str, attempts: list, target_model: str) -> dict[str, str]:
    return {
        "x-request-id": request_id,
        "x-gateway-model": target_model,
        "x-gateway-attempts": str(len(attempts)),
    }


@app.get("/")
async def root() -> dict[str, Any]:
    return {
        "service": "llm-gateway",
        "endpoints": ["/v1/chat/completions", "/v1/models", "/v1/gateway/usage"],
        "ops": ["/metrics", "/healthz"],
        "docs": "/docs",
    }


@app.get("/healthz")
async def healthz(request: Request) -> Response:
    try:
        await request.app.state.redis.ping()
    except Exception as exc:  # noqa: BLE001 - report any redis failure as unhealthy
        return JSONResponse(
            status_code=503, content={"status": "degraded", "redis": str(exc)}
        )
    return JSONResponse(status_code=200, content={"status": "ok", "redis": "ok"})


@app.get("/metrics")
async def metrics() -> Response:
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/v1/models")
async def list_models(request: Request, _: TeamConfig = Depends(current_team)) -> dict[str, Any]:
    config: GatewayConfig = request.app.state.config
    return {
        "object": "list",
        "data": [
            {
                "id": route,
                "object": "model",
                "owned_by": "llm-gateway",
                "metadata": {
                    "targets": [f"{t.provider}:{t.model}" for t in targets],
                },
            }
            for route, targets in config.routes.items()
        ],
    }


@app.get("/v1/gateway/usage")
async def usage(request: Request, team: TeamConfig = Depends(current_team)) -> dict[str, Any]:
    budget: BudgetTracker = request.app.state.budget
    status = await budget.status(team.name, team.monthly_budget_usd)
    BUDGET_REMAINING.labels(team=team.name).set(status.remaining_usd)
    return {
        "team": team.name,
        "budget": {
            "limit_usd": status.limit_usd,
            "spent_usd": status.spent_usd,
            "remaining_usd": status.remaining_usd,
            "resets_at": status.resets_at,
        },
        "rate_limit": {
            "rpm": team.rate_limit.rpm,
            "burst": team.rate_limit.burst,
        },
    }


@app.post("/v1/chat/completions")
async def chat_completions(
    request: Request,
    body: ChatCompletionRequest,
    team: TeamConfig = Depends(current_team),
):
    config: GatewayConfig = request.app.state.config
    gateway: GatewayRouter = request.app.state.gateway
    limiter: TokenBucket = request.app.state.rate_limiter
    budget: BudgetTracker = request.app.state.budget

    request_id = request.headers.get("x-request-id") or uuid.uuid4().hex[:16]

    if body.model not in config.routes:
        return error_response(
            404,
            f"Unknown model {body.model!r}. Available: {sorted(config.routes)}",
            code="model_not_found",
        )

    # 1. Per-team token bucket.
    decision = await limiter.consume(
        f"ratelimit:{team.name}",
        rate_per_second=team.rate_limit.refill_per_second,
        capacity=team.rate_limit.burst,
    )
    rate_headers = {
        "x-ratelimit-limit": str(decision.limit),
        "x-ratelimit-remaining": str(decision.remaining),
    }
    if not decision.allowed:
        RATELIMIT_REJECTIONS.labels(team=team.name).inc()
        retry_after = max(1.0, decision.retry_after_s)
        return error_response(
            429,
            (
                f"Rate limit exceeded for team {team.name!r} "
                f"({team.rate_limit.rpm} rpm, burst {team.rate_limit.burst})."
            ),
            code="rate_limit_exceeded",
            error_type="rate_limit_error",
            headers={**rate_headers, "retry-after": str(int(retry_after) + 1)},
        )

    # 2. Monthly budget.
    status = await budget.status(team.name, team.monthly_budget_usd)
    BUDGET_REMAINING.labels(team=team.name).set(status.remaining_usd)
    if status.exhausted:
        BUDGET_REJECTIONS.labels(team=team.name).inc()
        return error_response(
            402,
            (
                f"Monthly budget exhausted for team {team.name!r} "
                f"(${status.spent_usd:.4f} of ${status.limit_usd:.2f}). "
                f"Resets {status.resets_at}."
            ),
            code="budget_exhausted",
            error_type="insufficient_quota",
            headers=rate_headers,
        )

    payload = body.provider_payload()
    started = time.perf_counter()
    INFLIGHT.inc()

    try:
        if body.stream:
            return await _stream_response(
                request=request,
                body=body,
                payload=payload,
                team=team,
                request_id=request_id,
                started=started,
                rate_headers=rate_headers,
            )
        return await _buffered_response(
            request=request,
            body=body,
            payload=payload,
            team=team,
            request_id=request_id,
            started=started,
            rate_headers=rate_headers,
        )
    except UnknownRoute as exc:
        INFLIGHT.dec()
        return error_response(
            404,
            f"Unknown model {exc.route!r}. Available: {exc.available}",
            code="model_not_found",
        )
    except Exception:
        INFLIGHT.dec()
        REQUEST_DURATION.labels(team=team.name, route=body.model).observe(
            time.perf_counter() - started
        )
        REQUESTS.labels(
            team=team.name, route=body.model, model="", status="500"
        ).inc()
        raise


async def _buffered_response(
    *,
    request: Request,
    body: ChatCompletionRequest,
    payload: dict[str, Any],
    team: TeamConfig,
    request_id: str,
    started: float,
    rate_headers: dict[str, str],
):
    config: GatewayConfig = request.app.state.config
    gateway: GatewayRouter = request.app.state.gateway
    budget: BudgetTracker = request.app.state.budget

    try:
        completion = await gateway.complete(
            route=body.model, payload=payload, request_id=request_id
        )
    except AllProvidersFailed as exc:
        elapsed = time.perf_counter() - started
        INFLIGHT.dec()
        REQUEST_DURATION.labels(team=team.name, route=body.model).observe(elapsed)
        REQUESTS.labels(
            team=team.name, route=body.model, model="", status=str(exc.status_code)
        ).inc()
        logger.error(
            "request_id=%s route=%s all providers failed: %s",
            request_id,
            body.model,
            [a.error for a in exc.attempts],
        )
        return error_response(
            exc.status_code,
            f"All targets for route {body.model!r} failed.",
            code="upstream_unavailable",
            error_type="api_error",
            headers=rate_headers,
            extra={"attempts": [a.__dict__ for a in exc.attempts]},
        )

    model = completion.body.get("model") or completion.target.model
    _, _, cost = _record_usage(
        config, team=team.name, model=model, usage=completion.body.get("usage")
    )
    await budget.record(team.name, cost)
    remaining = await budget.spent(team.name)

    INFLIGHT.dec()
    REQUEST_DURATION.labels(team=team.name, route=body.model).observe(
        time.perf_counter() - started
    )
    REQUESTS.labels(
        team=team.name, route=body.model, model=model, status="200"
    ).inc()
    BUDGET_REMAINING.labels(team=team.name).set(
        max(0.0, team.monthly_budget_usd - remaining)
    )

    headers = {
        **_gateway_headers(request_id, completion.attempts, completion.target.model),
        **rate_headers,
    }
    return JSONResponse(content=completion.body, headers=headers)


async def _stream_response(
    *,
    request: Request,
    body: ChatCompletionRequest,
    payload: dict[str, Any],
    team: TeamConfig,
    request_id: str,
    started: float,
    rate_headers: dict[str, str],
):
    config: GatewayConfig = request.app.state.config
    gateway: GatewayRouter = request.app.state.gateway
    budget: BudgetTracker = request.app.state.budget

    try:
        handle = await gateway.stream(
            route=body.model, payload=payload, request_id=request_id
        )
    except AllProvidersFailed as exc:
        INFLIGHT.dec()
        REQUESTS.labels(
            team=team.name, route=body.model, model="", status=str(exc.status_code)
        ).inc()
        return error_response(
            exc.status_code,
            f"All targets for route {body.model!r} failed.",
            code="upstream_unavailable",
            error_type="api_error",
            headers=rate_headers,
            extra={"attempts": [a.__dict__ for a in exc.attempts]},
        )

    async def event_stream() -> AsyncIterator[bytes]:
        usage: dict[str, Any] = {}
        model = handle.target.model
        completed = False
        try:
            async for line in handle.response.aiter_lines():
                if not line:
                    continue
                yield f"{line}\n\n".encode()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    completed = True
                    continue
                try:
                    chunk = json.loads(data)
                except ValueError:
                    continue
                if chunk.get("usage"):
                    usage = chunk["usage"]
                if chunk.get("model"):
                    model = chunk["model"]
            completed = True
        except Exception:  # noqa: BLE001 - headers are already sent
            logger.exception("request_id=%s stream aborted mid-flight", request_id)
        finally:
            await handle.aclose()
            _, _, cost = _record_usage(
                config, team=team.name, model=model, usage=usage or None
            )
            await budget.record(team.name, cost)
            INFLIGHT.dec()
            REQUEST_DURATION.labels(team=team.name, route=body.model).observe(
                time.perf_counter() - started
            )
            REQUESTS.labels(
                team=team.name,
                route=body.model,
                model=model,
                status="200" if completed else "499",
            ).inc()
            status = await budget.status(team.name, team.monthly_budget_usd)
            BUDGET_REMAINING.labels(team=team.name).set(status.remaining_usd)

    headers = {
        **_gateway_headers(request_id, handle.attempts, handle.target.model),
        **rate_headers,
        "cache-control": "no-cache",
    }
    return StreamingResponse(
        event_stream(), media_type="text/event-stream", headers=headers
    )
