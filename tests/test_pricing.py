from app.config import Price
from app.pricing import compute_cost, usage_tokens


def test_usage_tokens_reads_prompt_and_completion():
    usage = {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150}
    assert usage_tokens(usage) == (120, 30)


def test_usage_tokens_handles_missing_usage():
    assert usage_tokens(None) == (0, 0)
    assert usage_tokens({}) == (0, 0)


def test_cost_is_per_million_tokens():
    price = Price(input=2.50, output=10.00)
    # 1M input tokens at $2.50/M + 500k output at $10.00/M = 2.50 + 5.00
    assert compute_cost(price, 1_000_000, 500_000) == 7.5


def test_unknown_model_costs_nothing():
    assert compute_cost(None, 1000, 1000) == 0.0
