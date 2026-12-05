"""Shared provider types."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Attempt:
    """One provider call made while resolving a route."""

    provider: str
    model: str
    status_code: int | None
    error: str | None
    latency_s: float
