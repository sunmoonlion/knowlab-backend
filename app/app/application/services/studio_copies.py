"""Author revisions from an immutable Studio snapshot. No browser-supplied draft."""

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.application.errors.exceptions import (
    BadRequestError,
    ConcurrencyConflictError,
    NotFoundError,
)
from app.application.ports.knowbots import MethodVersionRecord, WorkdraftRecord
from app.application.services.formal_methods import FormalMethodService, frozen_payload
from app.application.services.method_drafts import MethodDraftService
from app.domain.knowbots.formal_method import MethodDraftV2


class CopyBasis(BaseModel):
    model_config = ConfigDict(extra="forbid")
    digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    workdraft_id: UUID
    revision: int = Field(strict=True, ge=0)


def studio_snapshot(record: MethodVersionRecord) -> MethodDraftV2:
    contract = record.provenance.get("studio_draft")
    if contract is None:
        raise BadRequestError(
            "This version has no studio draft", code="method_draft_not_found"
        )
    try:
        draft = MethodDraftV2.model_validate(contract)
        if draft.to_definition().digest() != record.digest:
            raise ValueError("Mismatched studio snapshot")
        return draft
    except ValueError as exc:
        raise BadRequestError(
            "Invalid frozen studio snapshot", code="method_integrity"
        ) from exc


async def _same_copy(repo, current: WorkdraftRecord, origin: str) -> bool:
    # Only the explicit adoption of this exact version and retired revision can
    # resolve a lost response. A later edit or another copy requires a reread.
    cell = current.sources.get("element:declaration")
    ref = cell.get("ref") if isinstance(cell, dict) else None
    if not isinstance(ref, str) or not ref.startswith("record:"):
        return False
    try:
        entry_id = UUID(ref.removeprefix("record:"))
    except ValueError:
        return False
    entries = await repo.list_workdraft_entries([entry_id])
    return any(
        e.workdraft_id == current.id
        and e.actor_subject == current.owner_subject
        and e.path == "element:declaration"
        and e.kind == "accept"
        and e.suggestion_ref == origin
        for e in entries
    )


async def working_copy(
    methods: FormalMethodService,
    owner: str,
    mid: UUID,
    version: int,
    basis: CopyBasis | None = None,
):
    repo = methods.repo
    async with repo.transaction():
        if basis:
            await repo.lock_method(mid)
        frozen = await methods.get(owner, str(mid), version)
        draft = studio_snapshot(frozen)
        try:
            payload = frozen_payload(frozen)
            if (
                draft.variant != payload.draft.variant
                or frozen.source_workdraft_id != payload.validation.workdraft_id
                or frozen.provenance["revision"] != payload.validation.revision
            ):
                raise ValueError("Mismatched frozen revision")
        except (KeyError, ValueError, TypeError) as exc:
            raise ConcurrencyConflictError(
                "Review the original version", code="method_integrity"
            ) from exc
        current = await repo.get_method_workdraft(mid, for_update=basis is not None)
        if not current or current.owner_subject != owner:
            raise NotFoundError("No author workdraft", code="method_draft_not_found")
        source = payload.draft.source
        if basis:
            origin = (
                f"frozen:{mid}:{version}:{basis.digest}:"
                f"{basis.workdraft_id}:{basis.revision}"
            )
            conflict = ConcurrencyConflictError(
                "Review the current draft", code="workdraft_revision"
            )
            if basis.digest != frozen.digest:
                raise conflict
            if current.retired_studio_draft:
                if (current.id, current.revision) != (
                    basis.workdraft_id,
                    basis.revision,
                ):
                    raise conflict
                current = await MethodDraftService(repo).start_revision(
                    owner,
                    mid,
                    draft,
                    current,
                    source=source,
                    allowed_callers=payload.draft.allowed_callers,
                    suggestion_ref=origin,
                )
            elif current.revision != basis.revision + 1 or not await _same_copy(
                repo, current, origin
            ):
                raise conflict

        binding = (
            current.body.get("formal_method")
            or current.body.get("studio_binding")
            or {}
        )
        return dict(
            reference=payload.reference.model_dump(mode="json"),
            title=draft.title,
            purpose=draft.purpose,
            method_kind=draft.method_kind,
            created_at=frozen.created_at.isoformat(),
            next_version=await repo.method_head(mid) + 1,
            program=(
                dict(
                    source_id=source.source,
                    version=int(source.version),
                    digest=source.digest,
                )
                if source and source.kind == "registered_script"
                else None
            ),
            workdraft_id=str(current.id),
            revision=current.revision,
            active=not current.retired_studio_draft,
            same_program=bool(
                source
                and source.kind == "registered_script"
                and binding.get("source") == source.model_dump(mode="json")
            ),
        )
