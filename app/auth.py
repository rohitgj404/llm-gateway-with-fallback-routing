"""API key authentication: a bearer token identifies the team."""

from __future__ import annotations

from app.config import TeamConfig


class TeamRegistry:
    def __init__(self, teams: list[TeamConfig]) -> None:
        self._by_key: dict[str, TeamConfig] = {
            key: team for team in teams for key in team.api_keys
        }

    def resolve(self, authorization: str | None) -> TeamConfig | None:
        if not authorization:
            return None
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token:
            return None
        return self._by_key.get(token.strip())

    @property
    def team_count(self) -> int:
        return len({team.name for team in self._by_key.values()})
