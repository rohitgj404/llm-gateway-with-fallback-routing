import httpx
import pytest

from app.config import GatewayConfig, ProviderConfig, RouteTarget
from app.gateway import AllProvidersFailed, GatewayRouter, UnknownRoute
from app.providers.openai import OpenAIProvider

CONFIG = GatewayConfig(
    providers={"openai": ProviderConfig()},
    pricing={},
    routes={
        "smart": [
            RouteTarget(provider="openai", model="gpt-4o", timeout_s=5),
            RouteTarget(provider="openai", model="gpt-4o-mini", timeout_s=5),
        ]
    },
    teams=[],
)

PAYLOAD = {"messages": [{"role": "user", "content": "hello"}]}

OK_BODY = {
    "id": "chatcmpl-1",
    "model": "gpt-4o-mini",
    "choices": [{"message": {"role": "assistant", "content": "hi"}}],
    "usage": {"prompt_tokens": 8, "completion_tokens": 2},
}


def make_router(handler) -> tuple[GatewayRouter, list]:
    calls: list[dict] = []

    def recording_handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return handler(request, len(calls))

    client = httpx.AsyncClient(transport=httpx.MockTransport(recording_handler))
    provider = OpenAIProvider(ProviderConfig(), api_key="test", client=client)
    return GatewayRouter(CONFIG, {"openai": provider}), calls


async def test_failover_on_429():
    def handler(request, index):
        if index == 1:
            return httpx.Response(429, json={"error": {"message": "slow down"}})
        return httpx.Response(200, json=OK_BODY)

    router, calls = make_router(handler)
    result = await router.complete(route="smart", payload=PAYLOAD, request_id="req-1")

    assert len(calls) == 2
    assert result.target.model == "gpt-4o-mini"
    assert [a.status_code for a in result.attempts] == [429, 200]
    assert result.attempts[0].error == "http_429"
    assert result.body["choices"][0]["message"]["content"] == "hi"


@pytest.mark.parametrize("status", [500, 502, 503, 504])
async def test_failover_on_server_errors(status):
    def handler(request, index):
        if index == 1:
            return httpx.Response(status, json={"error": {"message": "boom"}})
        return httpx.Response(200, json=OK_BODY)

    router, _ = make_router(handler)
    result = await router.complete(route="smart", payload=PAYLOAD, request_id="req-2")
    assert len(result.attempts) == 2


async def test_failover_on_timeout():
    def handler(request, index):
        if index == 1:
            raise httpx.ConnectTimeout("timed out")
        return httpx.Response(200, json=OK_BODY)

    router, _ = make_router(handler)
    result = await router.complete(route="smart", payload=PAYLOAD, request_id="req-3")
    assert result.attempts[0].error == "timeout"
    assert result.target.model == "gpt-4o-mini"


async def test_client_error_is_not_retried():
    def handler(request, index):
        return httpx.Response(400, json={"error": {"message": "bad request"}})

    router, calls = make_router(handler)
    with pytest.raises(AllProvidersFailed) as excinfo:
        await router.complete(route="smart", payload=PAYLOAD, request_id="req-4")

    assert len(calls) == 1
    assert excinfo.value.attempts[0].status_code == 400


async def test_first_target_success_needs_one_call():
    def handler(request, index):
        return httpx.Response(200, json={**OK_BODY, "model": "gpt-4o"})

    router, calls = make_router(handler)
    result = await router.complete(route="smart", payload=PAYLOAD, request_id="req-5")

    assert len(calls) == 1
    assert result.target.model == "gpt-4o"
    assert result.attempts[0].status_code == 200


async def test_streaming_fails_over_before_first_byte():
    sse = b'data: {"id":"1","model":"gpt-4o-mini","choices":[{"delta":{"content":"hi"}}]}\n\n'

    def handler(request, index):
        if index == 1:
            return httpx.Response(503, content=b'{"error":{"message":"overloaded"}}')
        return httpx.Response(200, content=sse, headers={"content-type": "text/event-stream"})

    router, calls = make_router(handler)
    handle = await router.stream(route="smart", payload=PAYLOAD, request_id="req-6")
    try:
        lines = [line async for line in handle.response.aiter_lines() if line]
        assert lines and lines[0].startswith("data: ")
        assert len(calls) == 2
        assert handle.target.model == "gpt-4o-mini"
    finally:
        await handle.aclose()


async def test_unknown_route_raises():
    router, _ = make_router(lambda request, index: httpx.Response(200, json=OK_BODY))
    with pytest.raises(UnknownRoute):
        await router.complete(route="nope", payload=PAYLOAD, request_id="req-7")


async def test_requested_model_is_overridden_by_target():
    def handler(request, index):
        return httpx.Response(200, json=OK_BODY)

    router, calls = make_router(handler)
    await router.complete(
        route="smart", payload={**PAYLOAD, "model": "smart"}, request_id="req-8"
    )
    assert b'"model":"gpt-4o"' in calls[0].content
