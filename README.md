# LLM Gateway

A small, production-shaped proxy that every LLM call in your product can run
through. It speaks the OpenAI Chat Completions API, so an SDK only needs its
`base_url` changed — and you get team-level budgets, Redis-backed rate limits,
model-level failover and Prometheus metrics for free.

Point every service at the gateway instead of at OpenAI, and you can answer
questions like *"which team burned this month's budget"*, *"who is retry-storming
us into a 429"* and *"what happened when OpenAI returned 503 at 02:00"* from one
dashboard.

```
client ──▶ POST /v1/chat/completions ──▶ gateway
                                          ├─ auth: API key → team
                                          ├─ token bucket (Redis, atomic Lua)
                                          ├─ monthly budget check (Redis)
                                          └─ route: gpt-4o → gpt-4o-mini on 429/5xx/timeout
                                                     │
                                                     ▼
                                              api.openai.com
```

## What it does

| Concern | Implementation |
| --- | --- |
| Per-team budgets | Monthly USD counters in Redis; requests rejected with `402` once a team is out of budget |
| Rate limits | Token bucket per team in a single atomic Redis Lua script (`rpm` refill + `burst`), `429` with `Retry-After` |
| Provider failover | A route is an ordered chain of provider/model targets; `408/429/5xx` and timeouts fall through, `4xx` client errors do not |
| Observability | Prometheus `/metrics`, provisioned Grafana dashboard, request IDs forwarded upstream |
| Streaming | Server-sent events are relayed as-is; failover happens while opening the stream, so a client never sees a half-stream that switched models |
| Cost accounting | Token usage × a per-model price table, exposed as a counter and stored in the budget |

Endpoints:

- `POST /v1/chat/completions` — OpenAI-compatible proxy (streaming and buffered)
- `GET /v1/models` — the configured logical routes
- `GET /v1/gateway/usage` — the caller's spend, limit and rate limit
- `GET /metrics` — Prometheus exposition
- `GET /healthz` — includes a Redis ping
- `GET /docs` — generated OpenAPI docs

## Quickstart

```bash
cp .env.example .env          # add your OPENAI_API_KEY
docker compose up --build
```

| Service | URL |
| --- | --- |
| Gateway | http://localhost:8000 |
| Prometheus | http://localhost:9090 |
| Grafana | http://localhost:3000 (`admin` / `admin`, dashboard opens by default) |

Send a request with one of the demo team keys from `config/gateway.yaml`:

```bash
curl -s http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer sk-gw-alpha-demo-key" \
  -H "Content-Type: application/json" \
  -d '{"model": "smart", "messages": [{"role": "user", "content": "Hello!"}]}'
```

Use it from the OpenAI SDK by changing one line:

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8000/v1", api_key="sk-gw-alpha-demo-key")
print(client.chat.completions.create(
    model="smart", messages=[{"role": "user", "content": "Hello!"}]
).choices[0].message.content)
```

Streaming works the same way (`stream=True`). Check spend:

```bash
curl -s http://localhost:8000/v1/gateway/usage -H "Authorization: Bearer sk-gw-alpha-demo-key"
```

## Run it locally

You need three things: the gateway, a Redis, and something to proxy to (the
real OpenAI API or the bundled mock).

### 1. Install

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
```

### 2. Start Redis

Any of these works:

```bash
docker run -d --rm -p 6379:6379 redis:7-alpine        # if you have Docker
redis-server                                          # if Redis is installed
python scripts/dev_redis.py --port 6379               # in-memory, no install needed
```

### 3. Start the gateway

**Demo mode** — no API key, no spend. A mock OpenAI upstream answers (and can
fail on demand to show failover):

```bash
python scripts/mock_openai.py --port 8081 --fail-first 1     # terminal A

OPENAI_BASE_URL=http://127.0.0.1:8081/v1 OPENAI_API_KEY=mock \
  uvicorn app.main:app --reload --port 8000                  # terminal B
```

**Real mode** — with your OpenAI key in `.env` (or exported):

```bash
export OPENAI_API_KEY=sk-...
uvicorn app.main:app --reload --port 8000
```

Open http://localhost:8000/docs for the interactive API docs.

### 4. Send requests

```bash
# Normal call (in demo mode this consumed the mock's first call, which fails)
curl -s http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer sk-gw-alpha-demo-key" \
  -H "Content-Type: application/json" \
  -d '{"model": "smart", "messages": [{"role": "user", "content": "Hi"}]}' -D -
```

Things worth watching for in the response headers and output:

```bash
# Failover: mock returns 503 for gpt-4o, gpt-4o-mini answers.
# -> x-gateway-model: gpt-4o-mini, x-gateway-attempts: 2

# Streaming (SSE relayed line by line)
curl -sN http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer sk-gw-alpha-demo-key" \
  -H "Content-Type: application/json" \
  -d '{"model": "smart", "stream": true, "messages": [{"role": "user", "content": "Hi"}]}'

# Rate limit: team-beta allows 10 rpm with burst 5 -> the 6th quick call is 429
time (for i in $(seq 1 6); do
  curl -s -o /dev/null -w "%{http_code} " http://localhost:8000/v1/chat/completions \
    -H "Authorization: Bearer sk-gw-beta-demo-key" \
    -H "Content-Type: application/json" \
    -d '{"model": "fast", "messages": [{"role": "user", "content": "Hi"}]}'
done; echo)

# Spend and limits for a team
curl -s http://localhost:8000/v1/gateway/usage \
  -H "Authorization: Bearer sk-gw-alpha-demo-key"

# Metrics (notice gateway_provider_attempts_total{outcome="http_503"})
curl -s http://localhost:8000/metrics | grep '^gateway_'
```

Grafana/Prometheus only come up with the compose stack; locally you can inspect
`/metrics` directly or point any Prometheus at it.

### 5. Run the tests

```bash
pytest              # or: python -m pytest
```

## Configuration

Everything lives in `config/gateway.yaml` (override with `GATEWAY_CONFIG`).

```yaml
providers:
  openai:
    base_url: https://api.openai.com/v1
    api_key_env: OPENAI_API_KEY      # read from the environment, never in the file

pricing:                              # USD per 1M tokens
  gpt-4o:      { input: 2.50, output: 10.00 }
  gpt-4o-mini: { input: 0.15, output: 0.60 }

routes:
  smart:                              # fallback chain, tried in order
    - { provider: openai, model: gpt-4o,      timeout_s: 30 }
    - { provider: openai, model: gpt-4o-mini, timeout_s: 20 }

teams:
  - name: team-alpha
    api_keys: [sk-gw-alpha-demo-key]
    monthly_budget_usd: 25.00
    rate_limit: { rpm: 60, burst: 20 }   # 1 req/s sustained, 20 back to back
```

The demo keys in the committed config are for local use only — rotate them
before exposing the gateway.

### Failover semantics

| Upstream result | Behaviour |
| --- | --- |
| `200` | Returned, usage billed to the team |
| `429` (provider) | Next target |
| `500`, `502`, `503`, `504`, `529` | Next target |
| `408`, `409`, `425` | Next target |
| Timeout / connection error | Next target |
| `400`, `401`, `404`, `422` | Returned immediately — retrying cannot help |

If every target fails, the client gets `502` (`429`/`503` when all targets
agreed on that status) with an `attempts` array so the failure is debuggable
without digging through logs.

Responses carry `x-gateway-model` (what actually answered), `x-gateway-attempts`
and `x-ratelimit-remaining` so clients can see the routing decision.

## Metrics

| Metric | Type | Labels |
| --- | --- | --- |
| `gateway_requests_total` | counter | `team`, `route`, `model`, `status` |
| `gateway_request_duration_seconds` | histogram | `team`, `route` |
| `gateway_provider_attempts_total` | counter | `provider`, `model`, `outcome` |
| `gateway_provider_latency_seconds` | histogram | `provider`, `model` |
| `gateway_tokens_total` | counter | `team`, `model`, `kind` |
| `gateway_cost_usd_total` | counter | `team`, `model` |
| `gateway_ratelimit_rejections_total` | counter | `team` |
| `gateway_budget_rejections_total` | counter | `team` |
| `gateway_budget_remaining_usd` | gauge | `team` |
| `gateway_inflight_requests` | gauge | — |

`outcome` is `success`, `http_<status>`, `timeout` or `transport`, which makes
failover visible: a spike on `gateway_provider_attempts_total{outcome="http_503"}`
with flat request errors means the fallback is doing its job.

The Grafana dashboard (`config/grafana/dashboards/gateway-overview.json`) is
provisioned on startup and covers traffic, p95 latency, error/rejection rate,
spend, tokens, remaining budget per team, provider attempt outcomes and a team
filter.

## Layout

```
app/
  main.py            FastAPI app: auth → rate limit → budget → proxy
  gateway.py         failover router over a route's target chain
  ratelimit.py       atomic Redis token bucket (Lua)
  budget.py          monthly spend counters
  pricing.py         usage → USD
  metrics.py         Prometheus metrics
  auth.py            API key → team
  config.py          YAML schema + validation
  providers/openai.py  minimal async OpenAI client (buffered + SSE)
config/
  gateway.yaml        providers, pricing, routes, teams
  prometheus.yml
  grafana/            datasource + dashboard provisioning
tests/               failover, token bucket, budget, cost, API tests
```

## Design notes and trade-offs

- **The budget check reads, the spend write is async.** Hot path stays at one
  Redis round trip; a request that crosses the limit is refused on the next
  call. If you need a hard ceiling, reserve an estimate up front and reconcile
  against actual usage afterwards (a `reserve` → `settle` pair in `budget.py`).
- **Streaming cannot fail over mid-stream.** Once bytes reach the client, a
  broken upstream is visible to the client. The gateway asks OpenAI for
  `stream_options.include_usage` so streamed requests are billed too.
- **Model prices are configuration, not code.** When OpenAI changes a price,
  it's a YAML edit. Usage the provider does not report is billed at `$0` and
  shows up as a flat line in `gateway_cost_usd_total`.
- **Redis is the only state.** Everything is per-team keys with TTLs, so the
  gateway itself is stateless and scales horizontally.

## Tests

```bash
pytest
```

Coverage: token-bucket burst/refill/isolation, fallback on `429`/`5xx`/timeout,
no retry on `4xx`, streaming failover, budget exhaustion, cost math, and the
API surface (401/402/404/429/200, headers, usage endpoint).
