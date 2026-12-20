"""Use the author's exchanged token once. Never retry a write after a lost reply."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from app.application.errors.exceptions import (
    AppException,
    BadGatewayError,
    ServiceUnavailableError,
)
from app.application.services.workshop_contract import checked_reply, validate_request


class WorkshopEditorClient:
    def __init__(
        self,
        base: str,
        token: Callable[[], Awaitable[str]],
        owner_digest: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._base = base.rstrip("/")
        self._token = token
        self._owner = owner_digest
        self._transport = transport

    async def request(
        self, workdraft_id: UUID, draft_id: UUID, command: dict[str, Any]
    ) -> dict[str, Any] | None:
        validate_request(command)
        parsed = urlsplit(self._base)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.query
            or parsed.fragment
            or parsed.path != "/api/internal/v1/knowbot-runtime"
        ):
            raise ServiceUnavailableError(code="workshop_unconfigured")
        token = await self._token()
        try:
            async with (
                asyncio.timeout(20),
                httpx.AsyncClient(
                    transport=self._transport, timeout=15.0, follow_redirects=False
                ) as client,
            ):
                response = await client.post(
                    f"{self._base}/program-editor/{workdraft_id}/{draft_id}",
                    headers={
                        "Authorization": f"Bearer {token}",
                        "X-Owner-Digest": self._owner,
                    },
                    json=command,
                )
        except (httpx.HTTPError, TimeoutError) as exc:
            raise ServiceUnavailableError(code="workshop_editor_unavailable") from exc
        if response.status_code >= 500:
            raise ServiceUnavailableError(code="workshop_editor_unavailable")
        try:
            result = response.json()
        except (ValueError, RecursionError) as exc:
            raise BadGatewayError(code="workshop_editor_invalid") from exc
        if response.status_code != 200:
            code = result.get("code") if isinstance(result, dict) else None
            if (
                response.status_code in (400, 401, 403, 404, 409, 422)
                and isinstance(code, str)
                and code.isascii()
                and code.replace("_", "").isalnum()
                and len(code) <= 80
            ):
                raise AppException(code=code, status_code=response.status_code)
            raise BadGatewayError(code="workshop_editor_invalid")
        return checked_reply(result, workdraft_id, draft_id, command)
