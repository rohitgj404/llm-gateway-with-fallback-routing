"""Gateway settings read from the environment."""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    redis_url: str = "redis://localhost:6379/0"
    config_path: str = "config/gateway.yaml"
    log_level: str = "INFO"
    #: Optional override so the gateway can be pointed at a mock/self-hosted
    #: OpenAI-compatible endpoint during development.
    openai_base_url: str | None = None

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            redis_url=os.getenv("REDIS_URL", cls.redis_url),
            config_path=os.getenv("GATEWAY_CONFIG", cls.config_path),
            log_level=os.getenv("LOG_LEVEL", cls.log_level).upper(),
            openai_base_url=os.getenv("OPENAI_BASE_URL") or None,
        )
