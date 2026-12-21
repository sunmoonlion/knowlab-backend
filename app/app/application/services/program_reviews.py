"""Version proposals on a tool. KnowBench owns eligibility and program content."""

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

from app.application.errors.exceptions import ConcurrencyConflictError, NotFoundError
from app.application.ports.knowbots import GrantRecord, ProposalRecord, WorkdraftRecord
from app.application.services.knowbot_grants import live_incubation
from app.application.services.lab_desk import Item, LabDesk
from app.application.services.method_drafts import MethodDraftService
from app.domain.knowbots.formal_method import MethodDraftV2, ToolProcedure
from app.domain.knowbots.managed_capabilities_generated import (
    ProgramInterface,
    ProgramSelection,
)
from app.domain.knowbots.program_review import (
    PROPOSAL_PATH,
    ProgramDecision,
    ReviewChoice,
    ReviewScope,
    SuggestProgram,
)
from app.domain.security.staff_policy import VERSION


def changed():
    return ConcurrencyConflictError(
        "Reopen the program review", code="program_review_changed"
    )


def pin(program: ProgramInterface):
    return ProgramSelection.model_validate(
        program.model_dump(include=set(ProgramSelection.model_fields))
    )


@dataclass(frozen=True)
class Review:
    draft: WorkdraftRecord
    grant: GrantRecord
    request_version: int
    latest: ReviewScope | None
    proposal: ProposalRecord | None

    @property
    def open_scope(self):
        if self.latest and self.latest.closed_at is None:
            return self.latest
        return None

    def binding(self):
        procedure = MethodDraftV2.model_validate(self.draft.draft_contract).procedure
        if (
            not isinstance(procedure, ToolProcedure)
            or procedure.implementation.kind != "registered_script"
        ):
            raise changed()
        return procedure.implementation

    def matches(self):
        scope = self.open_scope
        if (
            not scope
            or scope.workdraft_id != self.draft.id
            or scope.request_version != self.request_version
            or scope.deadline != self.grant.expires_at
        ):
            return False
        adopted = bool(self.proposal and self.proposal.state == "accepted")
        if self.draft.revision != scope.revision + int(adopted):
            return False
        selected = scope.candidate if adopted else scope.original
        binding = self.binding()
        return (binding.source, binding.version, binding.digest, binding.entry) == (
            str(selected.source_id),
            str(selected.version),
            selected.digest,
            selected.entry,
        )

    def visible_proposal(self):
        row = self.proposal
        if not row or not self.matches():
            return None
        return {
            "id": str(row.id),
            "reason": row.reason,
            "state": row.state,
            "proposed_at": row.proposed_at.isoformat(),
        }

    def author_view(self):
        scope = self.open_scope
        return {
            "grant_id": str(self.grant.id),
            "deadline": self.grant.expires_at.isoformat()
            if self.grant.expires_at
            else None,
            "request_version": self.request_version,
            "revision": self.draft.revision,
            "previous": str(self.latest.id) if self.latest else None,
            "open": bool(scope),
            "candidate": scope.candidate.model_dump(mode="json")
            if scope and self.matches()
            else None,
            "proposal": self.visible_proposal(),
        }


class ProgramReviews:
    def __init__(self, methods):
        self.repo = methods.repo
        self.runtimes = methods.runtimes

    async def _context(self, request_id: UUID, owner: str, *, lock=False):
        if lock:
            await self.repo.lock_request(request_id)
        request = await self.repo.get_request(request_id)
        if not request or request.owner_subject != owner:
            raise NotFoundError()
        if request.incubation_mode != "platform":
            return None
        grant = live_incubation(
            await self.repo.list_grants([request_id]), datetime.now(UTC)
        )
        decision = await self.repo.get_acceptance(request_id, request.latest_version)
        if not (
            grant
            and grant.granted_by == owner
            and grant.status == "active"
            and not grant.ended_at
            and grant.expires_at
            and decision
            and decision.kind == "formal"
            and decision.accepted
        ):
            return None
        draft = await self.repo.get_workdraft(request_id, for_update=lock)
        if (
            not draft
            or not draft.draft_contract
            or not draft.method_id
            or draft.owner_subject != owner
            or draft.draft_contract.get("method_kind") != "tool"
        ):
            raise NotFoundError()
        latest = await self.repo.program_review(grant.id)
        proposals = (
            [
                p
                for p in await self.repo.list_proposals(request_id)
                if p.path == PROPOSAL_PATH
                and isinstance(p.value, dict)
                and p.value.get("review_id") == str(latest.id)
            ]
            if latest and not latest.closed_at
            else []
        )
        if len(proposals) > 1:
            raise changed()
        return Review(
            draft,
            grant,
            request.latest_version,
            latest,
            proposals[0] if proposals else None,
        )

    async def author(self, owner: str, mid: str, revision: int):
        row, _ = await MethodDraftService(self.repo).page(owner, mid, revision, "tool")
        if not row.request_id:
            return None
        ctx = await self._context(row.request_id, owner)
        if ctx and (ctx.draft.id != row.id or ctx.draft.revision != revision):
            raise changed()
        return ctx

    async def _version(
        self, owner: str, selected: ProgramSelection
    ) -> ProgramInterface:
        row = await self.runtimes.program_interface(
            "knowbench",
            owner,
            selected.source_id,
            selected.version,
            selected.digest,
            selected.entry,
        )
        if pin(row) != selected or not row.program_access:
            raise changed()
        return row

    async def _interfaces(self, owner: str, scope: ReviewScope):
        views = []
        for selected in (scope.original, scope.candidate):
            row = await self._version(owner, selected)
            # Deliberately exclude imported examples, schema defaults, paths,
            # credentials, transfer policy, private labels and sample evidence.
            views.append(
                {
                    "name": row.name,
                    "version": row.version,
                    "purpose": row.purpose,
                    "inputs": list(row.input_schema.get("properties", {})),
                    "outputs": list(row.output_schema.get("properties", {})),
                    "dependencies": list(row.dependencies),
                    "caller_limit": row.caller_limit,
                }
            )
        return views

    async def choose(self, owner: str, mid: str, body: ReviewChoice):
        ctx = await self.author(owner, mid, body.revision)
        if not ctx or (
            body.grant_id,
            body.deadline,
            body.request_version,
            body.previous,
        ) != (
            ctx.grant.id,
            ctx.grant.expires_at,
            ctx.request_version,
            ctx.latest.id if ctx.latest else None,
        ):
            raise changed()
        rid = ctx.grant.request_id
        new_scope = None
        if body.candidate:
            ref = ctx.binding()
            if (
                str(body.candidate.source_id) != ref.source
                or str(body.candidate.version) == ref.version
            ):
                raise changed()
            original = await self.runtimes.program_interface(
                "knowbench",
                owner,
                body.candidate.source_id,
                int(ref.version),
                ref.digest,
                ref.entry,
            )
            if not original.program_access or original.entry != ref.entry:
                raise changed()
            new_scope = ReviewScope(
                id=uuid4(),
                grant_id=ctx.grant.id,
                deadline=body.deadline,
                request_version=body.request_version,
                workdraft_id=ctx.draft.id,
                revision=body.revision,
                original=pin(original),
                candidate=body.candidate,
            )
            await self._version(owner, new_scope.candidate)
        elif not ctx.open_scope:
            raise changed()
        async with self.repo.transaction():
            if await self._context(rid, owner, lock=True) != ctx:
                raise changed()
            if ctx.open_scope:
                await self.repo.close_program_review(ctx.open_scope.id)
                if ctx.proposal and ctx.proposal.state == "pending":
                    await self.repo.update_proposal(
                        ctx.proposal.id, state="void", decided_at=datetime.now(UTC)
                    )
            if new_scope:
                await self.repo.open_program_review(new_scope)
            after = await self._context(rid, owner)
            if not after:
                raise changed()
            return after.author_view()

    async def operator(
        self,
        desk: LabDesk,
        item: Item,
        *,
        suggestion: SuggestProgram | None = None,
        withdraw: UUID | None = None,
    ):
        """Recheck the exact assignment after both remote interface lookups."""
        rid = item.life.request.id
        owner = item.life.request.owner_subject
        if item.kind != "incubate" or item.stage != "incubation" or not item.event:
            raise NotFoundError()
        event = item.event.operation_id
        ctx = await self._context(rid, owner)
        if not ctx or ctx.grant.id != item.basis:
            raise NotFoundError()
        scope = ctx.open_scope
        if not scope or not ctx.matches():
            if suggestion or withdraw:
                raise changed()
            return {"mode": "program", "review": None}
        if suggestion and (
            suggestion.assignment != event
            or suggestion.review_id != scope.id
            or suggestion.revision != scope.revision
            or ctx.proposal
        ):
            raise changed()
        if withdraw and (
            not ctx.proposal
            or ctx.proposal.id != withdraw
            or ctx.proposal.proposed_by != desk.actor.subject
            or ctx.proposal.state != "pending"
            or ctx.proposal.value["assignment"] != str(event)
        ):
            raise changed()
        # A withdrawal must still be possible after loss of center permission.
        versions = await self._interfaces(owner, scope) if not withdraw else []
        async with self.repo.transaction():
            verified = await desk.require(
                {"request_id": str(rid)},
                write=bool(suggestion or withdraw),
                operation="propose"
                if suggestion
                else "withdraw_proposal"
                if withdraw
                else "operator_workdraft",
                assignment=str(event),
            )
            if verified != item or ctx != await self._context(
                rid, owner, lock=bool(suggestion or withdraw)
            ):
                raise changed()
            if suggestion:
                row = ProposalRecord(
                    id=uuid4(),
                    request_id=rid,
                    path=PROPOSAL_PATH,
                    op="set",
                    value={"review_id": str(scope.id), "assignment": str(event)},
                    reason=suggestion.reason.strip(),
                    proposed_by=desk.actor.subject,
                    proposed_at=datetime.now(UTC),
                )
                await self.repo.add_proposals([row])
                return {"mode": "program", "proposal_id": str(row.id)}
            if withdraw:
                await self.repo.update_proposal(
                    withdraw, state="withdrawn", decided_at=datetime.now(UTC)
                )
                return {"mode": "program", "proposal_id": str(withdraw)}
            return {
                "mode": "program",
                "review": {
                    "review_id": str(scope.id),
                    "assignment": str(event),
                    "revision": ctx.draft.revision,
                    "current": int(ctx.binding().version),
                    "original": versions[0],
                    "candidate": versions[1],
                    "proposal": ctx.visible_proposal(),
                    "can_withdraw": bool(
                        ctx.proposal
                        and ctx.proposal.state == "pending"
                        and ctx.proposal.proposed_by == desk.actor.subject
                        and ctx.proposal.value["assignment"] == str(event)
                    ),
                },
            }

    async def _pending(self, owner, mid, revision, proposal_id):
        ctx = await self.author(owner, mid, revision)
        if not (
            ctx
            and ctx.proposal
            and ctx.proposal.id == proposal_id
            and ctx.proposal.state == "pending"
            and ctx.matches()
        ):
            raise changed()
        return ctx

    async def reject(self, owner: str, mid: str, body: ProgramDecision):
        async with self.repo.transaction():
            ctx = await self._pending(owner, mid, body.revision, body.proposal_id)
            rid = ctx.grant.request_id
            if (
                not ctx.open_scope
                or ctx.open_scope.id != body.review_id
                or ctx != await self._context(rid, owner, lock=True)
            ):
                raise changed()
            await self.repo.update_proposal(
                body.proposal_id, state="rejected", decided_at=datetime.now(UTC)
            )
            return {"proposal_id": str(body.proposal_id)}

    async def accept(self, owner, mid, proposal_id, contract_digest, patch):
        """Reuse the normal author save and its evidence under one transaction."""
        async with self.repo.transaction():
            ctx = await self._pending(owner, mid, patch.revision, proposal_id)
            scope = ctx.open_scope
            source = patch.source
            if (
                not scope
                or not ctx.proposal
                or not source
                or source.kind != "registered_script"
                or patch.allowed_callers is not None
            ):
                raise changed()
            if (
                source.source,
                source.version,
                source.digest,
                source.entry,
                contract_digest,
            ) != (
                str(scope.candidate.source_id),
                str(scope.candidate.version),
                scope.candidate.digest,
                scope.candidate.entry,
                scope.candidate.contract_digest,
            ):
                raise changed()
            rid = ctx.grant.request_id
            await self.repo.lock_method(UUID(mid))
            if ctx != await self._context(rid, owner, lock=True):
                raise changed()
            if not any(
                e.action == "claim"
                and e.stage == "incubation"
                and e.basis_id == scope.grant_id
                and str(e.operation_id) == ctx.proposal.value["assignment"]
                and e.expires_at > datetime.now(UTC)
                and e.policy_version == VERSION
                for e in await self.repo.latest_assignments([rid])
            ):
                raise changed()
            recorded = patch.model_copy(
                update={
                    "provenance_kind": "accept",
                    "suggestion_ref": f"proposal:{proposal_id}",
                }
            )
            result = await MethodDraftService(self.repo).patch(owner, mid, recorded)
            await self.repo.update_proposal(
                proposal_id, state="accepted", decided_at=datetime.now(UTC)
            )
            return result
