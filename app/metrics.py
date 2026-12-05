"""Prometheus metrics for the gateway.

All custom metrics are prefixed with ``gateway_`` so the provisioned Grafana
dashboard can select them with a single prefix match.
"""

from prometheus_client import Counter, Gauge, Histogram

REQUESTS = Counter(
    "gateway_requests",
    "Chat completion requests handled by the gateway.",
    ["team", "route", "model", "status"],
)

REQUEST_DURATION = Histogram(
    "gateway_request_duration_seconds",
    "End-to-end gateway latency (including provider time).",
    ["team", "route"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2, 4, 8, 16, 32, 64),
)

PROVIDER_ATTEMPTS = Counter(
    "gateway_provider_attempts",
    "Provider attempts, including failed attempts before a fallback succeeded.",
    ["provider", "model", "outcome"],
)

PROVIDER_LATENCY = Histogram(
    "gateway_provider_latency_seconds",
    "Latency of a single provider attempt.",
    ["provider", "model"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2, 4, 8, 16, 32),
)

TOKENS = Counter(
    "gateway_tokens",
    "Tokens billed by the upstream provider.",
    ["team", "model", "kind"],
)

COST = Counter(
    "gateway_cost_usd",
    "Estimated spend in USD, derived from provider usage and the price table.",
    ["team", "model"],
)

RATELIMIT_REJECTIONS = Counter(
    "gateway_ratelimit_rejections",
    "Requests rejected before reaching a provider because the team bucket was empty.",
    ["team"],
)

BUDGET_REJECTIONS = Counter(
    "gateway_budget_rejections",
    "Requests rejected because the team's monthly budget was exhausted.",
    ["team"],
)

BUDGET_REMAINING = Gauge(
    "gateway_budget_remaining_usd",
    "Remaining monthly budget for a team (refreshed on every request).",
    ["team"],
)

INFLIGHT = Gauge(
    "gateway_inflight_requests",
    "Requests currently being processed.",
)
