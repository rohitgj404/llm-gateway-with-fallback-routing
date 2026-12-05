"""Minimal async OpenAI chat-completions client.

Only the two shapes the gateway needs are implemented: a buffered call and a
streaming call. Errors are normalised into two exceptions so the router can
decide what is worth retrying without knowing anything about httpx.
"""

from __future__ import annotations

from typing import Any

import httpx

from app.config import ProviderConfig, RouteTarget


class ProviderHTTPError(Exception):
    """The provider answered with a non-2xx status."""

    def __init__(self, status_code: int, payload: Any) -> None:
        super().__init__(f"provider returned HTTP {status_code}")
        self.status_code = status_code
        self.payload = payload


class ProviderTransportError(Exception):
    """Connection level failure: timeout, reset, DNS, TLS, ..."""

    def __init__(self, message: str, *, timeout: bool = False) -> None:
        super().__init__(message)
        self.timeout = timeout


def _parse_body(raw: bytes) -> Any:
    try:
        return httpx.Response(200, content=raw).json()
    except ValueError:
        return {"error": {"message": raw.decode("utf-8", "replace")[:2000]}}


class OpenAIProvider:
    def __init__(
        self,
        config: ProviderConfig,
        *,
        api_key: str,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.config = config
        self.api_key = api_key
        self._client = client or httpx.AsyncClient()
        self._owns_client = client is None

    @property
    def name(self) -> str:
        return "openai"

    @property
    def client(self) -> httpx.AsyncClient:
        return self._client

    def _url(self) -> str:
        return f"{self.config.base_url.rstrip('/')}/chat/completions"

    def _headers(self, request_id: str | None) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        if request_id:
            headers["X-Request-Id"] = request_id
        return headers

    async def chat(
        self,
        target: RouteTarget,
        payload: dict[str, Any],
        *,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        body = {**payload, "model": target.model}
        try:
            response = await self._client.post(
                self._url(),
                json=body,
                headers=self._headers(request_id),
                timeout=target.timeout_s,
            )
        except httpx.TimeoutException as exc:
            raise ProviderTransportError(str(exc) or "timeout", timeout=True) from exc
        except httpx.TransportError as exc:
            raise ProviderTransportError(str(exc)) from exc

        if response.status_code >= 400:
            raise ProviderHTTPError(response.status_code, _parse_body(response.content))
        return response.json()

    async def open_stream(
        self,
        target: RouteTarget,
        payload: dict[str, Any],
        *,
        request_id: str | None = None,
    ) -> httpx.Response:
        """Start a streaming completion and return the live response.

        The caller owns the response and must ``aclose()`` it.
        """
        body = {**payload, "model": target.model}
        request = self._client.build_request(
            "POST",
            self._url(),
            json=body,
            headers=self._headers(request_id),
            timeout=target.timeout_s,
        )
        try:
            response = await self._client.send(request, stream=True)
        except httpx.TimeoutException as exc:
            raise ProviderTransportError(str(exc) or "timeout", timeout=True) from exc
        except httpx.TransportError as exc:
            raise ProviderTransportError(str(exc)) from exc

        if response.status_code >= 400:
            raw = await response.aread()
            await response.aclose()
            raise ProviderHTTPError(response.status_code, _parse_body(raw))
        return response

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()
