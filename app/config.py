"""Gateway configuration: providers, pricing, routes and teams."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator


class RateLimitConfig(BaseModel):
    """Token bucket settings for a team.

    ``rpm`` is the sustained refill rate (requests per minute) and ``burst``
    is the bucket capacity, i.e. how many requests may be served back to back.
    """

    rpm: int = Field(default=60, gt=0)
    burst: int = Field(default=20, gt=0)

    @property
    def refill_per_second(self) -> float:
        return self.rpm / 60.0


class TeamConfig(BaseModel):
    name: str = Field(min_length=1)
    api_keys: list[str] = Field(min_length=1)
    monthly_budget_usd: float = Field(gt=0)
    rate_limit: RateLimitConfig = Field(default_factory=RateLimitConfig)


class ProviderConfig(BaseModel):
    base_url: str = "https://api.openai.com/v1"
    api_key_env: str = "OPENAI_API_KEY"


class Price(BaseModel):
    """USD per 1M tokens."""

    input: float = Field(ge=0)
    output: float = Field(ge=0)


class RouteTarget(BaseModel):
    provider: str
    model: str
    timeout_s: float = Field(default=30.0, gt=0)


class GatewayConfig(BaseModel):
    providers: dict[str, ProviderConfig]
    pricing: dict[str, Price]
    routes: dict[str, list[RouteTarget]]
    teams: list[TeamConfig]

    @model_validator(mode="after")
    def _check_references(self) -> "GatewayConfig":
        for route, targets in self.routes.items():
            if not targets:
                raise ValueError(f"route {route!r} has no targets")
            for target in targets:
                if target.provider not in self.providers:
                    raise ValueError(
                        f"route {route!r} references unknown provider {target.provider!r}"
                    )
        names = [team.name for team in self.teams]
        if len(names) != len(set(names)):
            raise ValueError("team names must be unique")
        keys = [key for team in self.teams for key in team.api_keys]
        if len(keys) != len(set(keys)):
            raise ValueError("api keys must be unique across teams")
        return self


def default_config_path() -> Path:
    return Path(os.getenv("GATEWAY_CONFIG", "config/gateway.yaml"))


def load_config(path: str | Path | None = None) -> GatewayConfig:
    config_path = Path(path) if path else default_config_path()
    with config_path.open("rb") as handle:
        raw = yaml.safe_load(handle)
    return GatewayConfig.model_validate(raw)
