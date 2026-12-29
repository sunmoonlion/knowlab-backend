"""Method-first Five-Element authoring, C-L1 ledger & fractal gap resolution."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.application.errors.exceptions import (
    BadRequestError,
    ConcurrencyConflictError,
    NotFoundError,
)
from app.application.ports.knowbots import (
    KnowlabRepository,
    RequestRecord,
    WorkdraftRecord,
)
from app.application.services.knowbot_service import parse_id
from app.domain.knowbots.formal_method import (
    ArchetypeId,
    ExpectedDeliverableSpec,
    FormalMethodDefinition,
    MethodDraftV2,
    MethodRef,
    MethodVariantBinding,
    Orchestration,
    SupplyRecipeSpec,
    ToolProcedure,
    ValidationRule,
    build_engineering_archetype,
    extract_public_contract,
    project_contract_state,
)
from app.domain.knowbots.formal_method_admission import (
    FormalMethodDraft,
    FormalMethodSource,
)
from app.domain.knowbots.formal_method_compiler import (
    FrozenMethod,
    inject_shared_supply_steps,
    synthesize_variant_draft,
)
from app.domain.knowbots.managed_capabilities_generated import AccessRequirement
from app.domain.knowbots.workdraft import empty_body

AUTHOR_ROLE = "author"

EDITABLE_DRAFT_FIELDS = frozenset(
    {
        "title",
        "purpose",
        "applies_when",
        "excludes",
        "expected_deliverables",
        "access_ceiling",
        "procedure",
        "validation_rules",
        "approval_rules",
        "unconfirmed_paths",
    }
)


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


class CreateMethodDraftIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    method_id: uuid.UUID | None = None
    archetype: ArchetypeId = "S1"
    method_kind: Literal["tool", "expert"] = "expert"
    title: str = Field(min_length=1, max_length=200)
    purpose: str | None = Field(default=None, min_length=1, max_length=4000)
    applies_when: tuple[str, ...] | None = Field(default=None, max_length=30)
    excludes: tuple[str, ...] | None = Field(default=None, max_length=30)
    allowed_callers: tuple[Literal["host", "model"], ...] = ("host",)
    runtime: str = Field(default="knowbench", min_length=1, max_length=32)


class StudioEdit(BaseModel):
    """A page edit cannot supply a license, provenance or frozen contract."""

    model_config = ConfigDict(extra="forbid")
    revision: int = Field(strict=True, ge=0)
    elements: dict[str, Any]
    program_proposal_id: uuid.UUID | None = None
    program_access: AccessRequirement | None = None
    program_contract_digest: str | None = Field(
        default=None, pattern=r"^sha256:[a-f0-9]{64}$"
    )
    confirm_paths: tuple[str, ...] = ()
    allowed_callers: tuple[Literal["host", "model"], ...] | None = None
    operation_reference: str | None = Field(
        default=None, pattern=r"^sha256:[a-f0-9]{64}$"
    )
    installation: tuple[uuid.UUID, Annotated[int, Field(strict=True, ge=1)]] | None = (
        None
    )


class PatchMethodDraftIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision: int = Field(strict=True, ge=0)
    draft_contract: MethodDraftV2 | None = None
    elements: dict[str, Any] | None = None
    confirm_paths: tuple[str, ...] = ()
    source: FormalMethodSource | None = None
    allowed_callers: tuple[Literal["host", "model"], ...] | None = None
    htn_state: dict[str, Any] | None = None
    provenance_kind: Literal["edit", "accept", "copy"] = "edit"
    suggestion_ref: str | None = Field(default=None, max_length=200)


class SpawnGapChildIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision: int = Field(strict=True, ge=0)
    step_id: str = Field(min_length=1, max_length=64)
    node_id: str | None = Field(default=None, max_length=64)
    title: str = Field(min_length=1, max_length=200)
    purpose: str = Field(min_length=1, max_length=4000)
    kind: Literal["tool", "expert"] = "tool"
    archetype: ArchetypeId | None = None


class BindGapResolutionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision: int = Field(strict=True, ge=0)
    step_id: str = Field(min_length=1, max_length=64)
    child_reference: MethodRef


class HandoffSeedIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contract: Literal["knowbench/formal-handoff/v2"] = "knowbench/formal-handoff/v2"
    title: str = Field(min_length=1, max_length=200)
    goal: str = Field(min_length=1, max_length=4000)
    archetype: ArchetypeId = "S1"
    method_kind: Literal["tool", "expert"] = "expert"
    draft_contract: MethodDraftV2 | None = None
    htn_state: dict[str, Any] | None = None
    origin: dict[str, Any] | None = None


class CreateMethodVariantIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    parent_version: int = Field(strict=True, ge=1)
    variant_kind: Literal["direct", "supply"]
    label: str = Field(min_length=1, max_length=200)
    supply_recipe: SupplyRecipeSpec | None = None
    applies_when: tuple[str, ...] | None = Field(default=None, max_length=30)
    title: str | None = Field(default=None, min_length=1, max_length=200)
    confirm_declaration: bool = False
    variant_method_id: uuid.UUID | None = None
    revision: int | None = Field(default=None, strict=True, ge=0)
    runtime: str = Field(default="knowbench", min_length=1, max_length=32)


class RebindVariantsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_version: int | None = Field(default=None, strict=True, ge=1)
    runtime: str = Field(default="knowbench", min_length=1, max_length=32)


class InjectSharedSupplyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision: int = Field(strict=True, ge=0)
    target_step_ids: tuple[str, ...] = Field(min_length=1, max_length=64)
    supply_recipe: SupplyRecipeSpec | None = None
    source_variant_ref: MethodRef | None = None
    shared_prefix: str = Field(default="shared_supply", min_length=1, max_length=32)
    runtime: str = Field(default="knowbench", min_length=1, max_length=32)


class MethodDraftService:
    """Author-controlled Five-Element draft service with structured C-L1 ledger."""

    def __init__(
        self,
        repo: KnowlabRepository,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.repo = repo
        self.now = now

    async def list_drafts(
        self, owner: str, *, include_variants: bool = False
    ) -> list[dict[str, Any]]:
        rows = await self.repo.list_method_workdrafts(owner)
        top_items: list[dict[str, Any]] = []
        variant_by_parent: dict[str, list[dict[str, Any]]] = {}
        all_items: list[dict[str, Any]] = []
        for row in rows:
            if row.draft_contract is None or row.method_id is None:
                continue
            try:
                draft = MethodDraftV2.model_validate(row.draft_contract)
            except ValidationError:
                continue
            state = project_contract_state(draft)
            item: dict[str, Any] = {
                "method_id": str(row.method_id),
                "request_id": str(row.request_id) if row.request_id else None,
                "revision": row.revision,
                "archetype": draft.archetype_id,
                "method_kind": draft.method_kind,
                "title": draft.title,
                "purpose": draft.purpose,
                "ready_to_freeze": state["ready_to_freeze"],
                "parent_gap": row.parent_gap,
                "updated_at": row.updated_at.isoformat() if row.updated_at else None,
            }
            if draft.variant is not None:
                item["variant"] = draft.variant.model_dump(mode="json")
                parent_mid = str(draft.variant.variant_of.method_id)
                variant_by_parent.setdefault(parent_mid, []).append(item)
                all_items.append(item)
            else:
                top_items.append(item)
                all_items.append(item)
        if include_variants:
            return all_items
        for top in top_items:
            children = variant_by_parent.get(top["method_id"])
            if children:
                top["variant_drafts"] = children
        return top_items

    async def _current_draft(self, owner: str, method_id: str):
        mid = parse_id(method_id, "method")
        row = await self.repo.get_method_workdraft(mid)
        if row is None or row.owner_subject != owner or row.draft_contract is None:
            raise NotFoundError("No such method draft", code="method_draft_not_found")
        return row, MethodDraftV2.model_validate(row.draft_contract)

    async def get(self, owner: str, method_id: str) -> dict[str, Any]:
        row, draft = await self._current_draft(owner, method_id)
        return await self._view(row, draft)

    async def check_page(
        self,
        owner: str,
        method_id: str,
        revision: int,
        kind: Literal["tool", "expert"] | None,
    ) -> MethodDraftV2:
        _, draft = await self.page(owner, method_id, revision, kind)
        return draft

    async def page(
        self,
        owner: str,
        method_id: str,
        revision: int | None,
        kind: Literal["tool", "expert"] | None,
    ) -> tuple[WorkdraftRecord, MethodDraftV2]:
        async with self.repo.transaction():
            row, draft = await self._current_draft(owner, method_id)
            if kind is not None and draft.method_kind != kind:
                raise NotFoundError(
                    "No such method draft", code="method_draft_not_found"
                )
            if revision is not None and row.revision != revision:
                raise ConcurrencyConflictError(
                    "Draft changed since it was displayed", code="workdraft_revision"
                )
            return row, draft

    async def delete(self, owner: str, method_id: str, revision: int) -> None:
        mid = parse_id(method_id, "method")
        async with self.repo.transaction():
            await self.repo.lock_method(mid)
            current = await self.repo.get_method_workdraft(mid, for_update=True)
            if current is None or current.owner_subject != owner:
                raise NotFoundError(
                    "No such method draft", code="method_draft_not_found"
                )
            if current.draft_contract is None:
                return
            if current.revision != revision:
                raise ConcurrencyConflictError(
                    "Draft changed since it was displayed", code="workdraft_revision"
                )
            if await self.repo.tool_candidate(current.id):
                raise ConcurrencyConflictError(
                    "Finish or discard the tool program before deleting this draft",
                    code="tool_candidate_open",
                )
            await self.repo.retire_method_workdraft(current)

    async def create(self, owner: str, body: CreateMethodDraftIn) -> dict[str, Any]:
        mid = body.method_id or uuid.uuid4()
        starter = build_engineering_archetype(
            body.archetype,
            method_kind=body.method_kind,
            title=body.title,
        )
        updates: dict[str, Any] = {}
        confirmed: set[str] = set()
        if body.purpose is not None:
            updates["purpose"] = body.purpose
            confirmed.add("capability.purpose")
        if body.applies_when is not None:
            updates["applies_when"] = body.applies_when
            confirmed.add("capability.applies_when/0")
        if body.excludes is not None:
            updates["excludes"] = body.excludes
            confirmed.add("capability.excludes/0")
        if confirmed:
            updates["unconfirmed_paths"] = tuple(
                p for p in starter.unconfirmed_paths if p not in confirmed
            )
        draft = starter.model_copy(update=updates) if updates else starter

        async with self.repo.transaction():
            await self.repo.lock_method(mid)
            have_owner = await self.repo.method_owner(mid)
            if have_owner is not None and have_owner != owner:
                raise NotFoundError("No such method", code="method_not_found")
            if have_owner is None:
                await self.repo.create_method(mid, owner)
            if await self.repo.get_method_workdraft(mid, for_update=True) is not None:
                raise ConcurrencyConflictError(
                    "Method draft already exists", code="workdraft_revision"
                )
            initial_body = self._project_runtime_body(
                empty_body(),
                draft,
                source=None,
                allowed_callers=body.allowed_callers,
            )
            current = await self.repo.create_method_workdraft(
                method_id=mid,
                owner_subject=owner,
                body=initial_body,
                draft_contract=draft.model_dump(mode="json", by_alias=True),
            )
            sources = await self._record_provenance(
                current,
                owner,
                draft,
                source=None,
                allowed_callers=body.allowed_callers,
                kind="edit",
                suggestion_ref=None,
            )
            await self.repo.update_workdraft(
                current.id,
                body=initial_body,
                sources=sources,
                revision=1,
                draft_contract=draft.model_dump(mode="json", by_alias=True),
            )
            saved = await self.repo.get_method_workdraft(mid)
            assert saved is not None
        return await self._view(saved, draft)

    async def create_from_handoff(
        self,
        owner: str,
        body: HandoffSeedIn,
        *,
        method_id: uuid.UUID | None = None,
        request_id: uuid.UUID | None = None,
        source: FormalMethodSource | None = None,
        allowed_callers: tuple[Literal["host", "model"], ...] = ("host",),
    ) -> dict[str, Any]:
        mid = method_id or uuid.uuid4()
        if body.draft_contract is not None:
            draft = body.draft_contract
        else:
            starter = build_engineering_archetype(
                body.archetype,
                method_kind=body.method_kind,
                title=body.title,
            )
            draft = starter.model_copy(update={"purpose": body.goal})
        digest_hex = hashlib.sha256(
            _canonical_json(body.model_dump(mode="json")).encode()
        ).hexdigest()[:32]
        suggestion_ref = f"handoff:{digest_hex}"
        async with self.repo.transaction():
            await self.repo.lock_method(mid)
            current = None
            prior_owner = await self.repo.method_owner(mid)
            if prior_owner is None:
                await self.repo.create_method(mid, owner)
            elif prior_owner != owner:
                raise NotFoundError("No such method", code="method_not_found")
            else:
                current = await self.repo.get_method_workdraft(mid, for_update=True)
                if current and current.draft_contract is not None:
                    # Feedback must never replace the author’s in-progress edits.
                    return await self._view(
                        current, MethodDraftV2.model_validate(current.draft_contract)
                    )
            saved = await self.start_revision(
                owner,
                mid,
                draft,
                current,
                source=source,
                allowed_callers=allowed_callers,
                suggestion_ref=suggestion_ref,
                request_id=request_id,
                htn_state=body.htn_state,
            )
        return await self._view(saved, draft)

    async def start_revision(
        self,
        owner: str,
        mid: uuid.UUID,
        draft: MethodDraftV2,
        prior: WorkdraftRecord | None,
        *,
        source: FormalMethodSource | None,
        allowed_callers: tuple[Literal["host", "model"], ...],
        suggestion_ref: str,
        request_id: uuid.UUID | None = None,
        htn_state: dict[str, Any] | None = None,
    ) -> WorkdraftRecord:
        """Under the method lock, keep old requests and their approvals retired."""
        if prior and (prior.owner_subject != owner or not prior.retired_studio_draft):
            raise ConcurrencyConflictError(
                "An edit is in progress", code="workdraft_revision"
            )
        # A deleted unanchored draft still occupies the unique method slot.
        slot = None
        if prior and request_id is None:
            slot = await self.repo.get_method_workdraft(
                mid, for_update=True, unanchored=True
            )
            if slot and (slot.owner_subject != owner or not slot.retired_studio_draft):
                raise ConcurrencyConflictError(
                    "An edit is in progress", code="workdraft_revision"
                )
        revision = max(prior.revision if prior else 0, slot.revision if slot else 0) + 1
        initial = self._project_runtime_body(
            empty_body(), draft, source=source, allowed_callers=allowed_callers
        )
        contract = draft.model_dump(mode="json", by_alias=True)
        row = slot or await self.repo.create_method_workdraft(
            method_id=mid,
            owner_subject=owner,
            request_id=request_id,
            body=initial,
            draft_contract=contract,
            htn_state=htn_state,
        )
        sources = await self._record_provenance(
            row,
            owner,
            draft,
            source=source,
            allowed_callers=allowed_callers,
            kind="accept",
            suggestion_ref=suggestion_ref,
        )
        if slot:
            await self.repo.restore_method_workdraft(
                row.id,
                body=initial,
                sources=sources,
                revision=revision,
                draft_contract=contract,
            )
        else:
            await self.repo.update_workdraft(
                row.id,
                body=initial,
                sources=sources,
                revision=revision,
                draft_contract=contract,
                htn_state=htn_state,
            )
        saved = await self.repo.get_method_workdraft(mid)
        if saved is None or saved.id != row.id or saved.revision != revision:
            raise ConcurrencyConflictError(
                "Method draft changed", code="workdraft_revision"
            )
        return saved

    async def patch(
        self, owner: str, method_id: str, body: PatchMethodDraftIn
    ) -> dict[str, Any]:
        mid = parse_id(method_id, "method")
        if body.provenance_kind == "accept" and not body.suggestion_ref:
            raise BadRequestError(
                "Accepted AI/handoff proposals must carry suggestion_ref",
                code="provenance_ref_missing",
            )
        if body.provenance_kind != "accept" and body.suggestion_ref is not None:
            raise BadRequestError(
                "Only accepted suggestions may record suggestion_ref",
                code="provenance_ref_invalid",
            )
        async with self.repo.transaction():
            await self.repo.lock_method(mid)
            current = await self.repo.get_method_workdraft(mid, for_update=True)
            if (
                current is None
                or current.owner_subject != owner
                or current.draft_contract is None
            ):
                raise NotFoundError(
                    "No such method draft", code="method_draft_not_found"
                )
            if current.revision != body.revision:
                raise ConcurrencyConflictError(
                    "Method draft revision changed; reload before saving",
                    code="workdraft_revision",
                )
            prior_draft = MethodDraftV2.model_validate(current.draft_contract)
            raw_contract = dict(current.draft_contract)
            if body.draft_contract is not None:
                if body.draft_contract.variant != prior_draft.variant:
                    raise BadRequestError(
                        "Variant binding cannot be added, removed or altered "
                        "via generic patch",
                        code="formal_method_invalid",
                    )
                raw_contract = body.draft_contract.model_dump(
                    mode="json", by_alias=True
                )
            elif body.elements:
                unknown = set(body.elements) - EDITABLE_DRAFT_FIELDS
                if unknown:
                    raise BadRequestError(
                        "Cannot directly edit derived or unknown element: "
                        f"{sorted(unknown)}",
                        code="method_element_readonly",
                    )
                raw_contract.update(body.elements)
            if body.confirm_paths:
                existing_unconfirmed = list(raw_contract.get("unconfirmed_paths") or ())
                raw_contract["unconfirmed_paths"] = [
                    p for p in existing_unconfirmed if p not in set(body.confirm_paths)
                ]
            try:
                draft = MethodDraftV2.model_validate(raw_contract)
                project_contract_state(draft)
            except (ValidationError, ValueError) as exc:
                raise BadRequestError(
                    f"Five-Element contract invalid: {exc}",
                    code="formal_method_invalid",
                ) from exc

            existing_fm = (
                current.body.get("formal_method")
                or current.body.get("studio_binding")
                or {}
            )
            source_obj = (
                body.source
                if body.source is not None
                else (
                    FormalMethodSource.model_validate(existing_fm["source"])
                    if existing_fm.get("source")
                    else None
                )
            )
            callers = (
                body.allowed_callers
                if body.allowed_callers is not None
                else tuple(existing_fm.get("allowed_callers") or ("host",))
            )
            next_body = self._project_runtime_body(
                current.body, draft, source=source_obj, allowed_callers=callers
            )
            sources = await self._record_provenance(
                current,
                owner,
                draft,
                source=source_obj,
                allowed_callers=callers,
                kind=body.provenance_kind,
                suggestion_ref=body.suggestion_ref,
            )
            await self.repo.update_workdraft(
                current.id,
                body=next_body,
                sources=sources,
                revision=current.revision + 1,
                draft_contract=draft.model_dump(mode="json", by_alias=True),
                htn_state=body.htn_state,
            )
            saved = await self.repo.get_method_workdraft(mid)
            assert saved is not None
        return await self._view(saved, draft)

    async def ensure_runtime_anchor(
        self, owner: str, method_id: str, *, runtime: str = "knowbench"
    ) -> RequestRecord:
        """Lazily attach a self-mode RequestRecord for validation/trial/freeze."""
        mid = parse_id(method_id, "method")
        async with self.repo.transaction():
            await self.repo.lock_method(mid)
            current = await self.repo.get_method_workdraft(mid, for_update=True)
            if (
                current is None
                or current.owner_subject != owner
                or current.draft_contract is None
            ):
                raise NotFoundError(
                    "No such method draft", code="method_draft_not_found"
                )
            if current.request_id is not None:
                req = await self.repo.get_request(current.request_id)
                assert req is not None
                return req
            draft = MethodDraftV2.model_validate(current.draft_contract)
            problems = await self.verify_provenance(current, owner, draft)
            if problems:
                raise BadRequestError("; ".join(problems), code="method_source_invalid")
            req = await self.repo.create_request(
                owner_subject=owner,
                title=draft.title[:120] or "未命名方法",
                runtime=runtime,
                idea={
                    "kind": "method_contract_v2",
                    "method_id": str(mid),
                    "archetype": draft.archetype_id,
                    "purpose": draft.purpose,
                },
                cases=[],
                consent_version=1,
            )
            await self.repo.set_incubation_mode(req.id, "self")
            await self.repo.update_workdraft(
                current.id,
                body=current.body,
                sources=current.sources,
                revision=current.revision,
                request_id=req.id,
            )
            updated_req = await self.repo.get_request(req.id)
            assert updated_req is not None
            return updated_req

    async def spawn_gap_child(
        self, owner: str, parent_method_id: str, body: SpawnGapChildIn
    ) -> dict[str, Any]:
        """Spawn a fractal child method draft pre-bound to parent step slots."""
        pmid = parse_id(parent_method_id, "method")
        child_mid = uuid.uuid4()
        async with self.repo.transaction():
            await self.repo.lock_method(pmid)
            parent = await self.repo.get_method_workdraft(pmid, for_update=True)
            if (
                parent is None
                or parent.owner_subject != owner
                or parent.draft_contract is None
            ):
                raise NotFoundError(
                    "No such parent method draft", code="method_draft_not_found"
                )
            if parent.revision != body.revision:
                raise ConcurrencyConflictError(
                    "Parent draft revision changed", code="workdraft_revision"
                )
            parent_draft = MethodDraftV2.model_validate(parent.draft_contract)
            if not isinstance(parent_draft.procedure, Orchestration):
                raise BadRequestError(
                    "Only orchestration methods contain sub-step gaps",
                    code="formal_method_invalid",
                )
            step = next(
                (s for s in parent_draft.procedure.steps if s.id == body.step_id),
                None,
            )
            if step is None:
                raise NotFoundError("No such parent step", code="step_not_found")

            archetype: ArchetypeId = body.archetype or (
                "S4" if body.kind == "tool" else "S1"
            )
            starter = build_engineering_archetype(
                archetype, method_kind=body.kind, title=body.title
            )
            expected_specs = tuple(
                ExpectedDeliverableSpec(
                    promise_id=out_name,
                    summary=slot.description,
                    expected_domain_id=str(
                        slot.meaning.get("domain_id", "core.record.object")
                    ),
                    expected_schema=slot.schema_,
                )
                for out_name, slot in step.outputs.items()
            )
            rules = tuple(
                ValidationRule(
                    promise_id=spec.promise_id,
                    outputs=(spec.promise_id,),
                    check=f"满足父流程步骤 {body.step_id} 的输出契约",
                    evidence="步骤输入与输出结构核验",
                    on_failure="fail",
                )
                for spec in expected_specs
            )
            child_draft = starter.model_copy(
                update={
                    "purpose": body.purpose,
                    "expected_deliverables": expected_specs
                    or starter.expected_deliverables,
                    "validation_rules": rules or starter.validation_rules,
                    "unconfirmed_paths": (),
                }
            )
            gap_link = {
                "parent_method_id": str(pmid),
                "parent_revision": parent.revision,
                "step_id": body.step_id,
                "node_id": body.node_id,
                "expected_inputs": {
                    k: v.slot.model_dump(mode="json", by_alias=True)
                    for k, v in step.inputs.items()
                },
                "expected_outputs": {
                    k: v.model_dump(mode="json", by_alias=True)
                    for k, v in step.outputs.items()
                },
            }
            await self.repo.lock_method(child_mid)
            await self.repo.create_method(child_mid, owner)
            initial_body = self._project_runtime_body(
                empty_body(), child_draft, source=None, allowed_callers=("host",)
            )
            child_row = await self.repo.create_method_workdraft(
                method_id=child_mid,
                owner_subject=owner,
                body=initial_body,
                draft_contract=child_draft.model_dump(mode="json", by_alias=True),
                parent_gap=gap_link,
            )
            sources = await self._record_provenance(
                child_row,
                owner,
                child_draft,
                source=None,
                allowed_callers=("host",),
                kind="edit",
                suggestion_ref=None,
            )
            await self.repo.update_workdraft(
                child_row.id,
                body=initial_body,
                sources=sources,
                revision=1,
                draft_contract=child_draft.model_dump(mode="json", by_alias=True),
                parent_gap=gap_link,
            )
            saved_child = await self.repo.get_method_workdraft(child_mid)
            assert saved_child is not None
        return await self._view(saved_child, child_draft)

    async def bind_gap_resolution(
        self, owner: str, parent_method_id: str, body: BindGapResolutionIn
    ) -> dict[str, Any]:
        """Pin a frozen child MethodRef back into the parent orchestration step."""
        pmid = parse_id(parent_method_id, "method")
        ref = body.child_reference
        async with self.repo.transaction():
            await self.repo.lock_method(pmid)
            parent = await self.repo.get_method_workdraft(pmid, for_update=True)
            if (
                parent is None
                or parent.owner_subject != owner
                or parent.draft_contract is None
            ):
                raise NotFoundError(
                    "No such parent method draft", code="method_draft_not_found"
                )
            if parent.revision != body.revision:
                raise ConcurrencyConflictError(
                    "Parent draft revision changed", code="workdraft_revision"
                )
            frozen_child = await self.repo.method_version(ref.method_id, ref.version)
            if (
                frozen_child is None
                or frozen_child.owner_subject != owner
                or frozen_child.digest != ref.digest
            ):
                raise NotFoundError(
                    "Child method version is not frozen by this author",
                    code="method_not_found",
                )
            if (frozen_child.provenance or {}).get("variant") is not None:
                raise BadRequestError(
                    "Derived invocation variants cannot be referenced "
                    "as orchestration steps",
                    code="formal_variant_step_forbidden",
                )
            parent_draft = MethodDraftV2.model_validate(parent.draft_contract)
            if not isinstance(parent_draft.procedure, Orchestration):
                raise BadRequestError(
                    "Parent method is not an orchestration",
                    code="formal_method_invalid",
                )
            updated_steps = []
            matched = False
            for step in parent_draft.procedure.steps:
                if step.id == body.step_id:
                    matched = True
                    updated_steps.append(step.model_copy(update={"candidates": (ref,)}))
                else:
                    updated_steps.append(step)
            if not matched:
                raise NotFoundError("No such parent step", code="step_not_found")
            next_proc = parent_draft.procedure.model_copy(
                update={"steps": tuple(updated_steps)}
            )
            next_draft = parent_draft.model_copy(update={"procedure": next_proc})
            project_contract_state(next_draft)
            existing_fm = (
                parent.body.get("formal_method")
                or parent.body.get("studio_binding")
                or {}
            )
            source_obj = (
                FormalMethodSource.model_validate(existing_fm["source"])
                if existing_fm.get("source")
                else None
            )
            callers = tuple(existing_fm.get("allowed_callers") or ("host",))
            next_body = self._project_runtime_body(
                parent.body, next_draft, source=source_obj, allowed_callers=callers
            )
            sources = await self._record_provenance(
                parent,
                owner,
                next_draft,
                source=source_obj,
                allowed_callers=callers,
                kind="edit",
                suggestion_ref=None,
            )
            await self.repo.update_workdraft(
                parent.id,
                body=next_body,
                sources=sources,
                revision=parent.revision + 1,
                draft_contract=next_draft.model_dump(mode="json", by_alias=True),
            )
            saved_parent = await self.repo.get_method_workdraft(pmid)
            assert saved_parent is not None
        return await self._view(saved_parent, next_draft)

    async def verify_provenance(
        self, current: WorkdraftRecord, owner: str, draft: MethodDraftV2
    ) -> list[str]:
        """Verify structured C-L1 provenance for every non-derived Five-Element cell."""
        expected_cells = self._element_cells(current.body, draft)
        entry_ids = []
        for path in expected_cells:
            src = (current.sources or {}).get(path)
            if not isinstance(src, dict) or not str(src.get("ref", "")).startswith(
                "record:"
            ):
                return [f"Missing C-L1 provenance for {path}"]
            try:
                entry_ids.append(uuid.UUID(str(src["ref"]).removeprefix("record:")))
            except ValueError:
                return [f"Malformed C-L1 record reference for {path}"]
        entries = {e.id: e for e in await self.repo.list_workdraft_entries(entry_ids)}
        problems: list[str] = []
        for path, canonical_text in expected_cells.items():
            src = current.sources[path]
            rid = uuid.UUID(str(src["ref"]).removeprefix("record:"))
            entry = entries.get(rid)
            if (
                entry is None
                or entry.workdraft_id != current.id
                or entry.actor_subject != owner
                or entry.path != path
                or entry.text != canonical_text
            ):
                problems.append(f"Unverified C-L1 provenance at {path}")
        return problems

    def _element_cells(
        self, runtime_body: dict[str, Any] | None, draft: MethodDraftV2
    ) -> dict[str, str]:
        dumped = draft.model_dump(mode="json", by_alias=True)
        cells = {
            "element:declaration": _canonical_json(
                {
                    "title": dumped["title"],
                    "purpose": dumped["purpose"],
                    "applies_when": dumped["applies_when"],
                    "excludes": dumped["excludes"],
                    "expected_deliverables": dumped["expected_deliverables"],
                }
            ),
            "element:access_ceiling": _canonical_json(dumped["access_ceiling"]),
            "element:procedure": _canonical_json(dumped.get("procedure")),
            "element:validation_rules": _canonical_json(dumped["validation_rules"]),
            "element:approval_rules": _canonical_json(dumped["approval_rules"]),
        }
        fm = (runtime_body or {}).get("formal_method")
        if isinstance(fm, dict):
            cells["formal_method"] = _canonical_json(fm)
        if binding := (runtime_body or {}).get("studio_binding"):
            cells["studio_binding"] = _canonical_json(binding)
        return cells

    async def _record_provenance(
        self,
        current: WorkdraftRecord,
        owner: str,
        draft: MethodDraftV2,
        *,
        source: FormalMethodSource | None,
        allowed_callers: tuple[Literal["host", "model"], ...],
        kind: Literal["edit", "accept", "copy"],
        suggestion_ref: str | None,
    ) -> dict[str, Any]:
        next_body = self._project_runtime_body(
            current.body, draft, source=source, allowed_callers=allowed_callers
        )
        after_cells = self._element_cells(next_body, draft)
        prior_entries = {}
        existing_ids = []
        for src in (current.sources or {}).values():
            if isinstance(src, dict) and str(src.get("ref", "")).startswith("record:"):
                try:
                    existing_ids.append(
                        uuid.UUID(str(src["ref"]).removeprefix("record:"))
                    )
                except ValueError:
                    pass
        if existing_ids:
            prior_entries = {
                e.id: e for e in await self.repo.list_workdraft_entries(existing_ids)
            }
        sources = dict(current.sources or {})
        for path, text in after_cells.items():
            prev_src = (current.sources or {}).get(path)
            if isinstance(prev_src, dict) and str(prev_src.get("ref", "")).startswith(
                "record:"
            ):
                prev_id = uuid.UUID(str(prev_src["ref"]).removeprefix("record:"))
                prev_entry = prior_entries.get(prev_id)
                if (
                    prev_entry is not None
                    and prev_entry.workdraft_id == current.id
                    and prev_entry.path == path
                    and prev_entry.actor_subject == owner
                    and prev_entry.actor_role == AUTHOR_ROLE
                    and prev_entry.text == text
                ):
                    sources[path] = prev_src
                    continue
            record_kind = "edit" if kind == "copy" else kind
            entry = await self.repo.add_workdraft_entry(
                workdraft_id=current.id,
                kind=record_kind,
                actor_subject=owner,
                actor_role=AUTHOR_ROLE,
                path=path,
                text=text,
                suggestion_ref=suggestion_ref if record_kind == "accept" else None,
            )
            sources[path] = {
                "kind": "user_confirmed" if record_kind == "accept" else "user_text",
                "ref": f"record:{entry.id}",
            }
        return sources

    async def _resolve_supply_providers(
        self,
        owner: str,
        recipes: list[SupplyRecipeSpec],
        *,
        formal_methods: Any = None,
        runtime: str = "knowbench",
    ) -> dict[tuple[uuid.UUID, int], FrozenMethod]:
        from app.application.services.formal_methods import admitted_definition

        provider_refs = {
            (ref.method_id, ref.version, ref.digest): ref
            for recipe in recipes
            for ref in (step.provider for step in recipe.supply_steps)
        }
        if not provider_refs:
            return {}
        resolved: dict[tuple[uuid.UUID, int], FrozenMethod] = {}
        missing_shared: list[MethodRef] = []
        async with self.repo.transaction():
            for ref in sorted(
                provider_refs.values(), key=lambda r: (str(r.method_id), r.version)
            ):
                rec = await self.repo.method_version(ref.method_id, ref.version)
                if rec is not None and rec.owner_subject == owner:
                    if rec.digest != ref.digest:
                        raise ConcurrencyConflictError(
                            "Supply provider digest changed", code="method_integrity"
                        )
                    if (rec.provenance or {}).get("variant") is not None:
                        raise BadRequestError(
                            "A derived invocation variant cannot act as a "
                            "supply provider",
                            code="formal_variant_step_forbidden",
                        )
                    defn = admitted_definition(rec)
                    resolved[(ref.method_id, ref.version)] = FrozenMethod(
                        ref, defn, is_variant=False
                    )
                else:
                    if (
                        rec is not None
                        and (rec.provenance or {}).get("visibility") == "private"
                    ):
                        raise BadRequestError(
                            f"Supply provider {ref.method_id}@{ref.version} "
                            "is a private method owned by another author",
                            code="supply_provider_unauthorized",
                        )
                    missing_shared.append(ref)
        for ref in missing_shared:
            if formal_methods is None:
                raise BadRequestError(
                    "Author lacks incubation reference rights for supply "
                    f"provider {ref.method_id}@{ref.version}",
                    code="supply_provider_unauthorized",
                )
            page = await formal_methods._shared_tools(runtime, owner, reference=ref)
            if not page["items"] or not page["items"][0]["selected"]:
                raise BadRequestError(
                    "Author lacks incubation reference rights for supply "
                    f"provider {ref.method_id}@{ref.version}",
                    code="supply_provider_unauthorized",
                )
            defn = FormalMethodDefinition.model_validate(page["items"][0]["definition"])
            resolved[(ref.method_id, ref.version)] = FrozenMethod(
                ref, defn, is_variant=False
            )
        return resolved

    async def list_variants(
        self, owner: str, parent_method_id: str, *, version: int | None = None
    ) -> dict[str, Any]:
        from app.application.services.knowbot_methods import method_version_view

        pmid = parse_id(parent_method_id, "method")
        async with self.repo.transaction():
            have_owner = await self.repo.method_owner(pmid)
            draft_row = await self.repo.get_method_workdraft(pmid)
            if (have_owner is None or have_owner != owner) and (
                draft_row is None or draft_row.owner_subject != owner
            ):
                raise NotFoundError("No such method", code="method_not_found")
            frozen_rows = await self.repo.list_variants_of_method(owner, pmid, version)
            workdraft_rows = await self.repo.list_method_workdrafts(owner)

        draft_variants: list[dict[str, Any]] = []
        for row in workdraft_rows:
            if row.draft_contract is None or row.method_id is None:
                continue
            try:
                draft = MethodDraftV2.model_validate(row.draft_contract)
            except ValidationError:
                continue
            if draft.variant is None or draft.variant.variant_of.method_id != pmid:
                continue
            if version is not None and draft.variant.variant_of.version != version:
                continue
            state = project_contract_state(draft)
            draft_variants.append(
                {
                    "method_id": str(row.method_id),
                    "request_id": str(row.request_id) if row.request_id else None,
                    "revision": row.revision,
                    "title": draft.title,
                    "purpose": draft.purpose,
                    "variant": draft.variant.model_dump(mode="json"),
                    "unconfirmed_paths": list(draft.unconfirmed_paths),
                    "ready_to_freeze": state["ready_to_freeze"],
                    "updated_at": row.updated_at.isoformat()
                    if row.updated_at
                    else None,
                }
            )
        return {
            "method_id": str(pmid),
            "frozen_variants": [method_version_view(r) for r in frozen_rows],
            "draft_variants": draft_variants,
        }

    async def create_variant(
        self,
        owner: str,
        parent_method_id: str,
        body: CreateMethodVariantIn,
        *,
        formal_methods: Any = None,
    ) -> dict[str, Any]:
        from app.application.services.formal_methods import admitted_definition

        pmid = parse_id(parent_method_id, "method")
        async with self.repo.transaction():
            parent_rec = await self.repo.method_version(pmid, body.parent_version)
            if parent_rec is None or parent_rec.owner_subject != owner:
                raise NotFoundError("No such tool version", code="method_not_found")
            if (parent_rec.provenance or {}).get("variant") is not None:
                raise BadRequestError(
                    "Derived invocation variants cannot spawn nested variants",
                    code="formal_variant_step_forbidden",
                )
            parent_def = admitted_definition(parent_rec)
            if not isinstance(parent_def.procedure, ToolProcedure):
                raise BadRequestError(
                    "Only pure tool methods can spawn invocation variants",
                    code="formal_method_invalid",
                )
            parent_ref = MethodRef(
                method_id=parent_rec.method_id,
                version=parent_rec.version,
                digest=parent_rec.digest,
            )

        providers = await self._resolve_supply_providers(
            owner,
            [body.supply_recipe] if body.supply_recipe else [],
            formal_methods=formal_methods,
            runtime=body.runtime,
        )
        vmid = body.variant_method_id or uuid.uuid4()
        try:
            draft = synthesize_variant_draft(
                parent_ref,
                parent_def,
                variant_kind=body.variant_kind,
                label=body.label,
                supply_recipe=body.supply_recipe,
                resolved_providers=providers,
                applies_when=body.applies_when,
                title=body.title,
                confirm_declaration=body.confirm_declaration,
                variant_method_id=vmid,
            )
        except ValueError as exc:
            raise BadRequestError(str(exc), code="formal_method_invalid") from exc

        digest_hex = hashlib.sha256(
            _canonical_json(draft.model_dump(mode="json", by_alias=True)).encode()
        ).hexdigest()[:32]
        suggestion_ref = f"variant:{digest_hex}"

        async with self.repo.transaction():
            await self.repo.lock_method(vmid)
            prior_owner = await self.repo.method_owner(vmid)
            if prior_owner is not None and prior_owner != owner:
                raise NotFoundError("No such method", code="method_not_found")
            if prior_owner is None:
                await self.repo.create_method(vmid, owner)
            existing = await self.repo.get_method_workdraft(vmid, for_update=True)
            if existing is not None and existing.draft_contract is not None:
                if body.variant_method_id is None:
                    raise ConcurrencyConflictError(
                        "Variant method draft already exists", code="workdraft_revision"
                    )
                if body.revision is not None and existing.revision != body.revision:
                    raise ConcurrencyConflictError(
                        "Variant draft revision changed", code="workdraft_revision"
                    )
                prior_draft = MethodDraftV2.model_validate(existing.draft_contract)
                if (
                    prior_draft.variant is None
                    or prior_draft.variant.variant_of.method_id != pmid
                ):
                    raise BadRequestError(
                        "Target method draft does not belong to this parent tool",
                        code="formal_method_invalid",
                    )
                next_body = self._project_runtime_body(
                    existing.body, draft, source=None, allowed_callers=("host",)
                )
                sources = await self._record_provenance(
                    existing,
                    owner,
                    draft,
                    source=None,
                    allowed_callers=("host",),
                    kind="accept",
                    suggestion_ref=suggestion_ref,
                )
                await self.repo.update_workdraft(
                    existing.id,
                    body=next_body,
                    sources=sources,
                    revision=existing.revision + 1,
                    draft_contract=draft.model_dump(mode="json", by_alias=True),
                )
            elif existing is not None and existing.retired_studio_draft:
                initial_body = self._project_runtime_body(
                    empty_body(), draft, source=None, allowed_callers=("host",)
                )
                sources = await self._record_provenance(
                    existing,
                    owner,
                    draft,
                    source=None,
                    allowed_callers=("host",),
                    kind="accept",
                    suggestion_ref=suggestion_ref,
                )
                await self.repo.restore_method_workdraft(
                    existing.id,
                    body=initial_body,
                    sources=sources,
                    revision=existing.revision + 1,
                    draft_contract=draft.model_dump(mode="json", by_alias=True),
                )
            else:
                initial_body = self._project_runtime_body(
                    empty_body(), draft, source=None, allowed_callers=("host",)
                )
                current = await self.repo.create_method_workdraft(
                    method_id=vmid,
                    owner_subject=owner,
                    body=initial_body,
                    draft_contract=draft.model_dump(mode="json", by_alias=True),
                )
                sources = await self._record_provenance(
                    current,
                    owner,
                    draft,
                    source=None,
                    allowed_callers=("host",),
                    kind="accept",
                    suggestion_ref=suggestion_ref,
                )
                await self.repo.update_workdraft(
                    current.id,
                    body=initial_body,
                    sources=sources,
                    revision=1,
                    draft_contract=draft.model_dump(mode="json", by_alias=True),
                )
            saved = await self.repo.get_method_workdraft(vmid)
            assert saved is not None
        return await self._view(saved, draft)

    async def rebind_variants(
        self,
        owner: str,
        parent_method_id: str,
        target_version: int,
        body: RebindVariantsIn,
        *,
        formal_methods: Any = None,
    ) -> dict[str, Any]:
        from app.application.services.formal_methods import admitted_definition

        pmid = parse_id(parent_method_id, "method")
        source_ver = body.from_version or max(1, target_version - 1)
        async with self.repo.transaction():
            target_rec = await self.repo.method_version(pmid, target_version)
            if target_rec is None or target_rec.owner_subject != owner:
                raise NotFoundError("No such tool version", code="method_not_found")
            if (target_rec.provenance or {}).get("variant") is not None:
                raise BadRequestError(
                    "Target version is a variant, not a parent tool",
                    code="formal_method_invalid",
                )
            target_def = admitted_definition(target_rec)
            if not isinstance(target_def.procedure, ToolProcedure):
                raise BadRequestError(
                    "Only pure tool methods support variant co-rebinding",
                    code="formal_method_invalid",
                )
            target_ref = MethodRef(
                method_id=target_rec.method_id,
                version=target_rec.version,
                digest=target_rec.digest,
            )
            prior_variants = list(
                await self.repo.list_variants_of_method(owner, pmid, source_ver)
            )

        recipes = []
        parsed_variants: list[
            tuple[Any, MethodVariantBinding, FormalMethodDefinition]
        ] = []
        for vr in prior_variants:
            vb = MethodVariantBinding.model_validate(vr.provenance["variant"])
            v_def = admitted_definition(vr)
            if vb.supply_recipe is not None:
                recipes.append(vb.supply_recipe)
            parsed_variants.append((vr, vb, v_def))

        providers = await self._resolve_supply_providers(
            owner, recipes, formal_methods=formal_methods, runtime=body.runtime
        )
        rebound: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        for vr, vb, v_def in parsed_variants:
            same_promises = (
                target_def.capability_declaration.promises
                == v_def.capability_declaration.promises
            )
            try:
                draft = synthesize_variant_draft(
                    target_ref,
                    target_def,
                    variant_kind=vb.variant_kind,
                    label=vb.label,
                    supply_recipe=vb.supply_recipe,
                    resolved_providers=providers,
                    applies_when=v_def.capability_declaration.applies_when,
                    title=v_def.capability_declaration.title,
                    confirm_declaration=same_promises,
                    variant_method_id=vr.method_id,
                )
                if same_promises and not draft.unconfirmed_paths:
                    draft = draft.model_copy(
                        update={
                            "purpose": v_def.capability_declaration.purpose,
                            "excludes": v_def.capability_declaration.excludes,
                            "validation_rules": v_def.how_to_validate,
                        }
                    )
                    draft.to_definition()
            except ValueError as exc:
                skipped.append(
                    {
                        "variant_method_id": str(vr.method_id),
                        "label": vb.label,
                        "reason": str(exc),
                    }
                )
                continue

            digest_hex = hashlib.sha256(
                _canonical_json(draft.model_dump(mode="json", by_alias=True)).encode()
            ).hexdigest()[:32]
            suggestion_ref = f"variant:{digest_hex}"

            async with self.repo.transaction():
                await self.repo.lock_method(vr.method_id)
                existing = await self.repo.get_method_workdraft(
                    vr.method_id, for_update=True
                )
                if existing is not None and existing.draft_contract is not None:
                    next_body = self._project_runtime_body(
                        existing.body, draft, source=None, allowed_callers=("host",)
                    )
                    sources = await self._record_provenance(
                        existing,
                        owner,
                        draft,
                        source=None,
                        allowed_callers=("host",),
                        kind="accept",
                        suggestion_ref=suggestion_ref,
                    )
                    await self.repo.update_workdraft(
                        existing.id,
                        body=next_body,
                        sources=sources,
                        revision=existing.revision + 1,
                        draft_contract=draft.model_dump(mode="json", by_alias=True),
                    )
                elif existing is not None and existing.retired_studio_draft:
                    initial_body = self._project_runtime_body(
                        empty_body(), draft, source=None, allowed_callers=("host",)
                    )
                    sources = await self._record_provenance(
                        existing,
                        owner,
                        draft,
                        source=None,
                        allowed_callers=("host",),
                        kind="accept",
                        suggestion_ref=suggestion_ref,
                    )
                    await self.repo.restore_method_workdraft(
                        existing.id,
                        body=initial_body,
                        sources=sources,
                        revision=existing.revision + 1,
                        draft_contract=draft.model_dump(mode="json", by_alias=True),
                    )
                else:
                    initial_body = self._project_runtime_body(
                        empty_body(), draft, source=None, allowed_callers=("host",)
                    )
                    current = await self.repo.create_method_workdraft(
                        method_id=vr.method_id,
                        owner_subject=owner,
                        body=initial_body,
                        draft_contract=draft.model_dump(mode="json", by_alias=True),
                    )
                    sources = await self._record_provenance(
                        current,
                        owner,
                        draft,
                        source=None,
                        allowed_callers=("host",),
                        kind="accept",
                        suggestion_ref=suggestion_ref,
                    )
                    await self.repo.update_workdraft(
                        current.id,
                        body=initial_body,
                        sources=sources,
                        revision=1,
                        draft_contract=draft.model_dump(mode="json", by_alias=True),
                    )
                saved = await self.repo.get_method_workdraft(vr.method_id)
                assert saved is not None
                next_ver = await self.repo.method_head(vr.method_id) + 1
            view = await self._view(saved, draft)
            rebound.append({**view, "next_version": next_ver})

        return {
            "parent_reference": target_ref.model_dump(mode="json"),
            "from_version": source_ver,
            "rebound": rebound,
            "skipped": skipped,
        }

    async def inject_shared_supply(
        self,
        owner: str,
        method_id: str,
        body: InjectSharedSupplyIn,
        *,
        formal_methods: Any = None,
    ) -> dict[str, Any]:
        mid = parse_id(method_id, "method")
        recipe = body.supply_recipe
        if recipe is None and body.source_variant_ref is not None:
            vref = body.source_variant_ref
            async with self.repo.transaction():
                vrec = await self.repo.method_version(vref.method_id, vref.version)
                if vrec is None or vrec.digest != vref.digest:
                    raise NotFoundError(
                        "Source variant version not found", code="method_not_found"
                    )
                if (
                    vrec.owner_subject != owner
                    and (vrec.provenance or {}).get("visibility") == "private"
                ):
                    raise BadRequestError(
                        "Cannot read supply recipe of another author's private variant",
                        code="supply_provider_unauthorized",
                    )
                raw_vb = (vrec.provenance or {}).get("variant")
                if not raw_vb:
                    raise BadRequestError(
                        "Referenced method is not an invocation variant",
                        code="formal_method_invalid",
                    )
                vb = MethodVariantBinding.model_validate(raw_vb)
                if vb.supply_recipe is None:
                    raise BadRequestError(
                        "Referenced variant is a direct variant without supply_recipe",
                        code="formal_method_invalid",
                    )
                recipe = vb.supply_recipe
        if recipe is None:
            raise BadRequestError(
                "Provide supply_recipe or source_variant_ref",
                code="formal_method_invalid",
            )

        providers = await self._resolve_supply_providers(
            owner, [recipe], formal_methods=formal_methods, runtime=body.runtime
        )
        async with self.repo.transaction():
            await self.repo.lock_method(mid)
            current = await self.repo.get_method_workdraft(mid, for_update=True)
            if (
                current is None
                or current.owner_subject != owner
                or current.draft_contract is None
            ):
                raise NotFoundError(
                    "No such method draft", code="method_draft_not_found"
                )
            if current.revision != body.revision:
                raise ConcurrencyConflictError(
                    "Method draft revision changed; reload before saving",
                    code="workdraft_revision",
                )
            draft = MethodDraftV2.model_validate(current.draft_contract)
            try:
                next_draft = inject_shared_supply_steps(
                    draft,
                    target_step_ids=body.target_step_ids,
                    supply_recipe=recipe,
                    resolved_providers=providers,
                    shared_prefix=body.shared_prefix,
                )
                project_contract_state(next_draft)
            except ValueError as exc:
                raise BadRequestError(str(exc), code="formal_method_invalid") from exc

            existing_fm = (
                current.body.get("formal_method")
                or current.body.get("studio_binding")
                or {}
            )
            source_obj = (
                FormalMethodSource.model_validate(existing_fm["source"])
                if existing_fm.get("source")
                else None
            )
            callers = tuple(existing_fm.get("allowed_callers") or ("host",))
            next_body = self._project_runtime_body(
                current.body, next_draft, source=source_obj, allowed_callers=callers
            )
            digest_hex = hashlib.sha256(
                _canonical_json(recipe.model_dump(mode="json", by_alias=True)).encode()
            ).hexdigest()[:32]
            sources = await self._record_provenance(
                current,
                owner,
                next_draft,
                source=source_obj,
                allowed_callers=callers,
                kind="accept",
                suggestion_ref=f"shared-supply:{digest_hex}",
            )
            await self.repo.update_workdraft(
                current.id,
                body=next_body,
                sources=sources,
                revision=current.revision + 1,
                draft_contract=next_draft.model_dump(mode="json", by_alias=True),
            )
            saved = await self.repo.get_method_workdraft(mid)
            assert saved is not None
        return await self._view(saved, next_draft)

    @staticmethod
    def _project_runtime_body(
        base_body: dict[str, Any] | None,
        draft: MethodDraftV2,
        *,
        source: FormalMethodSource | None,
        allowed_callers: tuple[Literal["host", "model"], ...],
    ) -> dict[str, Any]:
        """Project MethodDraftV2 into FormalMethodDraft when definition is complete."""
        doc = dict(base_body or empty_body())
        try:
            defn = draft.to_definition()
            fm = FormalMethodDraft(
                definition=defn,
                source=source,
                allowed_callers=allowed_callers,
                variant=draft.variant,
            )
            doc.pop("studio_binding", None)
            doc["formal_method"] = fm.model_dump(mode="json", by_alias=True)
        except (ValidationError, ValueError):
            doc.pop("formal_method", None)
            doc["studio_binding"] = {
                "source": source.model_dump(mode="json") if source else None,
                "allowed_callers": list(allowed_callers),
                **(
                    {"variant": draft.variant.model_dump(mode="json")}
                    if draft.variant is not None
                    else {}
                ),
            }
        return doc

    async def _view(self, row: WorkdraftRecord, draft: MethodDraftV2) -> dict[str, Any]:
        projection = project_contract_state(draft)
        provenance_issues = await self.verify_provenance(row, row.owner_subject, draft)
        public_view = None
        definition_digest = None
        try:
            defn = draft.to_definition()
            definition_digest = defn.digest()
            public_view = extract_public_contract(defn).model_dump(
                mode="json", by_alias=True
            )
        except (ValidationError, ValueError):
            pass
        fm = (row.body or {}).get("formal_method") or {}
        binding = fm or row.body.get("studio_binding") or {}
        saved_draft = None
        if fm and definition_digest:
            try:
                candidate = FormalMethodDraft.model_validate(fm)
                if (
                    candidate.definition.digest() == definition_digest
                    and candidate.variant == draft.variant
                ):
                    saved_draft = fm
            except ValidationError:
                pass
        if row.method_id is None:
            raise NotFoundError("No such method draft", code="method_draft_not_found")
        async with self.repo.transaction():
            feedback = await self.repo.method_feedback(row.method_id)
        return {
            "method_id": str(row.method_id),
            "request_id": str(row.request_id) if row.request_id else None,
            "workdraft_id": str(row.id),
            "revision": row.revision,
            "draft_contract": draft.model_dump(mode="json", by_alias=True),
            "variant": draft.variant.model_dump(mode="json")
            if draft.variant is not None
            else None,
            "projection": projection,
            "public_contract": public_view,
            "definition_digest": definition_digest,
            "formal_method": saved_draft,
            "source": binding.get("source"),
            "allowed_callers": binding.get("allowed_callers", ["host"]),
            "feedback": feedback,
            "htn_state": row.htn_state,
            "parent_gap": row.parent_gap,
            "sources": row.sources,
            "provenance_verified": not provenance_issues,
            "provenance_issues": provenance_issues,
        }
