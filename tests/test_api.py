import pytest

pytest.importorskip("fakeredis")

import fakeredis  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.gateway import Completion  # noqa: E402
from app.main import app  # noqa: E402
from app.providers.base import Attempt  # noqa: E402
from app.config import RouteTarget  # noqa: E402

TEAM_CONFIG = """
providers:
  openai:
    base_url: https://api.openai.com/v1
    api_key_env: OPENAI_API_KEY
pricing:
  gpt-4o-mini:
    input: 0.15
    output: 0.60
routes:
  smart:
    - provider: openai
      model: gpt-4o-mini
teams:
  - name: alpha
    api_keys: ["sk-test-alpha"]
    monthly_budget_usd: 10.0
    rate_limit:
      rpm: 60
      burst: 100
  - name: tight
    api_keys: ["sk-test-tight"]
    monthly_budget_usd: 1.0
    rate_limit:
      rpm: 1
      burst: 1
  - name: broke
    api_keys: ["sk-test-broke"]
    monthly_budget_usd: 0.5
    rate_limit:
      rpm: 60
      burst: 100
"""

REPLY = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "model": "gpt-4o-mini",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}}],
    "usage": {"prompt_tokens": 1000, "completion_tokens": 1000},
}

BODY = {"model": "smart", "messages": [{"role": "user", "content": "hi"}]}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    config_file = tmp_path / "gateway.yaml"
    config_file.write_text(TEAM_CONFIG)
    monkeypatch.setenv("GATEWAY_CONFIG", str(config_file))
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/9")

    fake = fakeredis.FakeAsyncRedis()
    monkeypatch.setattr("app.main.Redis.from_url", lambda *args, **kwargs: fake)

    with TestClient(app) as test_client:
        yield test_client


def stub_provider(test_client, calls: list):
    async def complete(*, route, payload, request_id):
        calls.append(payload)
        target = RouteTarget(provider="openai", model="gpt-4o-mini")
        attempts = [Attempt("openai", "gpt-4o-mini", 200, None, 0.01)]
        return Completion(body=REPLY, target=target, attempts=attempts)

    test_client.app.state.gateway.complete = complete


def test_missing_key_is_401(client):
    response = client.post("/v1/chat/completions", json=BODY)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_api_key"


def test_bad_key_is_401(client):
    response = client.post(
        "/v1/chat/completions", json=BODY, headers={"Authorization": "Bearer nope"}
    )
    assert response.status_code == 401


def test_unknown_model_is_404(client):
    calls: list = []
    stub_provider(client, calls)
    response = client.post(
        "/v1/chat/completions",
        json={**BODY, "model": "does-not-exist"},
        headers={"Authorization": "Bearer sk-test-alpha"},
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "model_not_found"


def test_success_records_spend_and_headers(client):
    calls: list = []
    stub_provider(client, calls)

    response = client.post(
        "/v1/chat/completions",
        json=BODY,
        headers={"Authorization": "Bearer sk-test-alpha"},
    )
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "hi"
    assert response.headers["x-gateway-model"] == "gpt-4o-mini"
    assert response.headers["x-gateway-attempts"] == "1"
    assert "x-ratelimit-remaining" in response.headers

    usage = client.get(
        "/v1/gateway/usage", headers={"Authorization": "Bearer sk-test-alpha"}
    ).json()
    # 1000 input @0.15/M + 1000 output @0.60/M = 0.00075
    assert usage["budget"]["spent_usd"] == pytest.approx(0.00075, abs=1e-9)


def test_rate_limit_returns_429_with_retry_after(client):
    stub_provider(client, [])
    headers = {"Authorization": "Bearer sk-test-tight"}

    first = client.post("/v1/chat/completions", json=BODY, headers=headers)
    second = client.post("/v1/chat/completions", json=BODY, headers=headers)

    assert first.status_code == 200
    assert second.status_code == 429
    assert second.json()["error"]["code"] == "rate_limit_exceeded"
    assert int(second.headers["retry-after"]) >= 1


def test_exhausted_budget_returns_402(client):
    import asyncio

    asyncio.run(client.app.state.budget.record("broke", 5.0))

    response = client.post(
        "/v1/chat/completions",
        json=BODY,
        headers={"Authorization": "Bearer sk-test-broke"},
    )
    assert response.status_code == 402
    assert response.json()["error"]["code"] == "budget_exhausted"


def test_models_endpoint_lists_routes(client):
    response = client.get(
        "/v1/models", headers={"Authorization": "Bearer sk-test-alpha"}
    )
    assert response.status_code == 200
    assert [m["id"] for m in response.json()["data"]] == ["smart"]


def test_metrics_endpoint_exposes_gateway_series(client):
    response = client.get("/metrics")
    assert response.status_code == 200
    assert b"gateway_requests_total" in response.content
