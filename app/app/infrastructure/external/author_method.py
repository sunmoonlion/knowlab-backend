"""KnowLab verifies the same historical author record for enrolment and editing."""

from uuid import UUID

from pydantic import JsonValue

from app.application.classification_replica import Pending
from app.application.errors.exceptions import (
    AppException,
    BadGatewayError,
    ConcurrencyConflictError,
    ServiceUnavailableError,
)
from app.application.ports.knowbots import MethodVersionRecord
from app.application.services.formal_methods import admitted_definition, frozen_payload
from app.domain.knowbots.formal_method_admission import FreezeFormalMethod
from app.domain.method_classification import AuthorEdit, AuthorView, ClassificationEdit
from app.infrastructure.external.classification_sync import classification_client
from app.infrastructure.external.method_holding import (
    Digest,
    HoldingNotice,
    fingerprint,
)
from app.infrastructure.external.service_client import ServiceClient, service_relation


def author_notice(record: MethodVersionRecord) -> HoldingNotice:
    definition = admitted_definition(record)
    frozen = frozen_payload(record)
    v = frozen.validation
    p = record.provenance
    command = FreezeFormalMethod(
        request_id=v.request_id,
        revision=v.revision,
        run_id=v.run_id,
        visibility=frozen.visibility,
    )
    kind = "tool" if definition.procedure.kind == "direct" else "expert"
    if (
        p["confirmed_by"] != record.owner_subject
        or v.workdraft_id != record.source_workdraft_id
        or p["workdraft_id"] != str(v.workdraft_id)
        or p["revision"] != v.revision
        or p["method_kind"] != kind
        or command.digest() != record.command_digest
    ):
        raise ValueError("Inconsistent freeze")
    info = definition.capability_declaration
    ports = definition.interfaces()
    return HoldingNotice(
        method_id=record.method_id,
        version=record.version,
        digest=record.digest,
        kind=kind,
        operation=v.run_id,
        subject=record.owner_subject,
        author=record.owner_subject,
        proof=fingerprint(frozen.model_dump(mode="json", by_alias=True)),
        issued_at=record.created_at,
        title=info.title,
        purpose=info.purpose,
        inputs=[i["slot"]["description"] for i in ports["inputs"].values()],
        outputs=[i["slot"]["description"] for i in ports["outputs"].values()],
        conditions=list(info.applies_when)
        + [f"不适用 · {item}" for item in info.excludes],
    )


class ClassifyVersion(ClassificationEdit):
    digest: Digest


async def classification(
    record: MethodVersionRecord,
    *,
    change: ClassifyVersion | None = None,
    operation: UUID | None = None,
) -> dict[str, JsonValue]:
    if change and change.digest != record.digest:
        raise ConcurrencyConflictError(code="method_version_changed")
    try:
        n = author_notice(record)
    except (ValueError, KeyError) as error:
        raise ConcurrencyConflictError(code="holding_identity_conflict") from error
    binding = service_relation("knowbase", "user-data-directory")
    if not binding:
        raise ServiceUnavailableError(code="knowbase_unconfigured")
    path = f"/api/internal/v1/method-holdings/author/{n.operation}/classification"
    proof = fingerprint(n.model_dump(mode="json"))
    command = None
    if change:
        command = AuthorEdit(
            **change.model_dump(exclude={"digest"}), payload_sha256=proof
        ).model_dump(mode="json")
        operation = change.operation
    elif operation:
        path += f"?operation={operation}"
    status, body = await ServiceClient(binding, timeout=5).request(
        "POST" if change else "GET", path, json=command, accept=(403, 404, 409, 422)
    )
    if status in (403, 404, 409, 422) and isinstance(body, dict) and body.get("code"):
        raise AppException(status_code=status, code=str(body["code"])[:80])
    invalid = BadGatewayError(code="classification_receipt_invalid")
    try:
        view = AuthorView.model_validate(body)
    except ValueError as error:
        raise invalid from error
    assignment = view.assignment
    if (
        status != 200
        or view.payload_sha256 != proof
        or view.author_operation != n.operation
        or (view.operation is None) != (assignment is None)
        or (operation is not None and view.operation != operation)
    ):
        raise invalid
    if change and (
        not assignment
        or assignment.revision != change.expected_revision + 1
        or assignment.classification_revision != change.classification_revision
        or set(assignment.affiliations) != set(change.service_industries)
        or sorted(t for group in assignment.affiliations.values() for t in group)
        != sorted(change.specialties)
    ):
        raise invalid
    result = view.model_dump(mode="json", include={"operation", "assignment"})
    result["reference"] = {
        "method_id": str(n.method_id),
        "version": n.version,
        "digest": n.digest,
    }
    # Reading a past receipt must not depend on today's vocabulary.
    if operation is None:
        result["vocabulary"] = await _options()
    return result


async def _options() -> dict[str, JsonValue] | None:
    client = classification_client()
    if not client:
        return None
    try:
        current = await client.refresh()
    except (AppException, Pending, ValueError, OSError):
        return None
    fields = {"label", "code", "active", "parent", "industry"}
    return {
        "classification_revision": current.revision,
        "industries": [
            n.model_dump(include=fields) for n in current.definition.industries
        ],
        "specialties": [
            n.model_dump(include=fields) for n in current.definition.specialties
        ],
    }
