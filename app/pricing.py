"""Cost accounting from OpenAI-style token usage."""

from __future__ import annotations

from app.config import Price


def usage_tokens(usage: dict | None) -> tuple[int, int]:
    """Return ``(prompt_tokens, completion_tokens)`` from a usage object."""
    if not usage:
        return 0, 0

    prompt = usage.get("prompt_tokens")
    completion = usage.get("completion_tokens")

    # Some providers only return the nested details object.
    if not isinstance(prompt, (int, float)):
        details = usage.get("prompt_tokens_details") or {}
        prompt = details.get("total_tokens", 0)
    if not isinstance(completion, (int, float)):
        details = usage.get("completion_tokens_details") or {}
        completion = details.get("total_tokens", 0)

    total = usage.get("total_tokens")
    if isinstance(total, (int, float)) and not prompt and not completion:
        prompt = total

    return int(prompt or 0), int(completion or 0)


def compute_cost(price: Price | None, prompt_tokens: int, completion_tokens: int) -> float:
    if price is None:
        return 0.0
    input_cost = prompt_tokens / 1_000_000 * price.input
    output_cost = completion_tokens / 1_000_000 * price.output
    return input_cost + output_cost
