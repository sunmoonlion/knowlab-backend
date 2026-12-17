"""Only KnowService can attest to the current staff / author relationship."""

from functools import lru_cache

from pydantic import ValidationError

from app.application.dto.relationship import ConflictReceipt, LabCheck
from app.application.errors.exceptions import BadGatewayError, ServiceUnavailableError
from app.infrastructure.external.service_client import ServiceClient, service_relation


@lru_cache(maxsize=1)
def _client() -> ServiceClient:
    relation = service_relation("knowservice", "lab-conflict")
    if not relation:
        raise ServiceUnavailableError(code="lab_check_unconfigured")
    return ServiceClient(relation, timeout=5)


async def check_lab_relationship(request: LabCheck) -> ConflictReceipt:
    try:
        status, data = await _client().request(
            "POST",
            "/api/internal/v1/accounts/lab-conflict",
            json=request.model_dump(mode="json"),
        )
        if status != 200:
            raise ServiceUnavailableError(code="conflict_unavailable")
        receipt = ConflictReceipt.model_validate(data)
        if not receipt.covers(request.source, request.issue):
            raise ServiceUnavailableError(code="conflict_unavailable")
        return receipt
    except (BadGatewayError, ServiceUnavailableError, ValidationError):
        raise ServiceUnavailableError(code="conflict_unavailable") from None
