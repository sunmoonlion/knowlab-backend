"""Coordinate a private program and tool binding without replaying remote work."""

from dataclasses import replace
from uuid import UUID

from app.application.errors.exceptions import (
    AppException,
    BadGatewayError,
    ConcurrencyConflictError,
    ValidationError,
)
from app.application.ports.workshop_editor import EditorClient, ToolCandidate
from app.application.services.formal_methods import FormalMethodService
from app.application.services.knowbot_service import parse_id
from app.application.services.method_drafts import MethodDraftService, StudioEdit
from app.application.services.workshop_contract import validate_request
from app.domain.knowbots.managed_capabilities_generated import AccessRequirement
from app.domain.knowbots.program_binding import managed_program_access
from app.domain.knowbots.tool_candidate import (
    AdoptProgram,
    EditProgram,
    ResolveProgram,
    candidate_ports,
)


def _changed():
    return ConcurrencyConflictError(
        "Review the current program candidate", code="tool_candidate_changed"
    )


def _view(row: ToolCandidate | None, result=None):
    return dict(
        draft_id=str(row.draft_id) if row else None,
        state=row.state if row else "empty",
        result=result,
        intent=row.intent if row else None,
        registered=row.registered if row else None,
        bound_revision=row.bound_revision if row else None,
    )


class WorkshopEditor:
    def __init__(
        self,
        methods: FormalMethodService,
        client: EditorClient,
        owner: str,
        method_id: str,
    ):
        self.methods = methods
        self.repo = methods.repo
        self.drafts = MethodDraftService(self.repo)
        self.client = client
        self.owner = owner
        self.method_id = method_id
        self.mid = parse_id(method_id, "method")

    async def _locked(self, revision: int | None, operation: UUID | None = None):
        await self.repo.lock_method(self.mid)
        page, draft = await self.drafts.page(
            self.owner, self.method_id, revision, "tool"
        )
        row = await self.repo.tool_candidate(page.id, operation=operation)
        return page, row, draft

    async def originals(self, revision: int, after: UUID | None):
        page, draft = await self.drafts.page(
            self.owner, self.method_id, revision, "tool"
        )
        procedure = draft.procedure
        if (
            not procedure
            or procedure.kind != "direct"
            or procedure.implementation.kind != "registered_script"
        ):
            raise _changed()
        result = await self.client.originals(after)
        await self.drafts.check_page(self.owner, self.method_id, page.revision, "tool")
        return result

    async def edit(self, edit: EditProgram):
        cmd = edit.command
        validate_request(cmd)
        action = cmd["action"]
        if action in ("adopt", "check_adoption") or (
            edit.lookup_operation and action != "open"
        ):
            raise ValidationError(code="workshop_command_invalid")
        async with self.repo.transaction():
            page, row, _ = await self._locked(edit.revision, edit.lookup_operation)
            if row and edit.draft_id and row.draft_id != edit.draft_id:
                raise _changed()
            if action == "open":
                if not row:
                    return _view(None)
            elif row is None:
                if (
                    not edit.draft_id
                    or action not in ("save", "inspect")
                    or (
                        action == "save"
                        and (
                            cmd["body"]["revision"] != 0
                            or cmd["body"]["origin"] is not None
                        )
                    )
                ):
                    raise _changed()
                row = ToolCandidate(edit.draft_id, page.id)
                if action == "save":
                    await self.repo.save_tool_candidate(row, previous=None)
            elif not edit.draft_id or row.state != "editing":
                raise _changed()
        if row.state == "registering":
            return _view(await self._register(row, query=True))
        if row.state != "editing":
            return _view(row)
        result = await self.client.request(page.id, row.draft_id, cmd)
        async with self.repo.transaction():
            current, stored, draft = await self._locked(edit.revision)
            if page.id != current.id or (action != "inspect" and row != stored):
                raise _changed()
            if action in ("discard", "open") and result and result.get("operation_id"):
                if result.get("saved"):
                    raise _changed()
                row = replace(row, state="discarded")
                await self.repo.save_tool_candidate(row, previous="editing")
            rendered = _view(row, result)
            if action == "candidate" and result:
                rendered.update(candidate_ports(result, draft))
                rendered["result"] = dict(result)
                rendered["program_access"] = rendered["result"].pop("program_access")
            return rendered

    async def _review(self, row: ToolCandidate, request: AdoptProgram):
        candidate = await self.client.request(
            row.workdraft_id,
            row.draft_id,
            dict(
                action="candidate",
                revision=request.candidate_revision,
                stamp=request.stamp,
            ),
        )
        if not candidate or candidate["source"]["digest"] != request.digest:
            raise _changed()
        if not candidate.get("program_access") or (
            AccessRequirement.model_validate(candidate["program_access"])
            != request.binding.program_access
        ):
            raise _changed()
        try:
            request.binding.check(candidate["source"]["program_contract"])
        except ValueError as exc:
            raise ValidationError(code="program_interface_mismatch") from exc
        trial = await self.client.request(
            row.workdraft_id,
            row.draft_id,
            dict(
                action="trials",
                operation=str(request.trial_id),
                body=dict(
                    draft_id=str(row.draft_id),
                    revision=request.candidate_revision,
                    stamp=request.stamp,
                    digest=request.digest,
                ),
            ),
        )
        if (
            not trial
            or trial["state"] != "succeeded"
            or trial["comparison"] != "matched"
            or trial.get("entry_key")
            != (
                request.binding.entry
                if candidate["source"]["program_contract"].get("alternatives")
                else None
            )
            or trial["requested_python"]
            != candidate["source"]["program_contract"]["environment"]["version"]
            or not trial["received_inputs"]
        ):
            raise ConcurrencyConflictError(
                "Review the independent trial", code="tool_trial_required"
            )

    async def adopt(self, request: AdoptProgram):
        intent = request.model_dump(mode="json", by_alias=True)
        async with self.repo.transaction():
            page, existing, draft = await self._locked(None, request.operation_id)
            if existing:
                if existing.intent != intent:
                    raise _changed()
                row = existing
            else:
                if draft.access_ceiling and not managed_program_access(draft):
                    raise _changed()
                if page.revision != request.revision:
                    raise ConcurrencyConflictError(code="workdraft_revision")
                row = await self.repo.tool_candidate(page.id)
                if (
                    not row
                    or row.draft_id != request.draft_id
                    or row.state != "editing"
                ):
                    raise _changed()
        if existing:
            if row.state == "registering":
                row = await self._register(row, query=True)
            return _view(row)
        await self._review(row, request)
        async with self.repo.transaction():
            _, current, _ = await self._locked(request.revision)
            if current != row:
                raise _changed()
            row = replace(
                row,
                state="registering",
                operation_id=request.operation_id,
                intent=intent,
            )
            await self.repo.save_tool_candidate(row, previous="editing")
        row = await self._register(row, query=False)
        return await self.resolve(
            ResolveProgram(
                revision=request.revision,
                operation_id=request.operation_id,
                action="bind",
            )
        )

    async def _register(self, row: ToolCandidate, *, query: bool):
        request = AdoptProgram.model_validate(row.intent)
        try:
            result = await self.client.request(
                row.workdraft_id, row.draft_id, request.command(query=query)
            )
        except AppException as exc:
            # Only a definitive refusal on the original request unlocks editing.
            if (
                not query
                and exc.status_code in (400, 401, 403, 404, 409, 422)
                and exc.code != "idempotency_conflict"
            ):
                async with self.repo.transaction():
                    _, current, _ = await self._locked(None, row.operation_id)
                    if current == row:
                        await self.repo.save_tool_candidate(
                            ToolCandidate(row.draft_id, row.workdraft_id),
                            previous="registering",
                        )
            raise
        if not result:
            if query:
                return row
            raise BadGatewayError(code="workshop_editor_invalid")
        saved = result["saved"]
        try:
            request.binding.check(saved["program_contract"])
        except (KeyError, ValueError, TypeError) as exc:
            raise BadGatewayError(code="workshop_editor_invalid") from exc
        async with self.repo.transaction():
            _, current, _ = await self._locked(None, row.operation_id)
            if not current or current.intent != row.intent:
                raise _changed()
            if current.state != "registering":
                if current.registered != saved:
                    raise _changed()
                return current
            row = replace(row, state="registered", registered=saved)
            await self.repo.save_tool_candidate(row, previous="registering")
        return row

    async def resolve(self, cmd: ResolveProgram):
        async with self.repo.transaction():
            page, row, _ = await self._locked(None, cmd.operation_id)
            if not row or row.state == "registering":
                raise _changed()
            if row.state in ("bound", "released"):
                if (cmd.action == "bind") != (row.state == "bound"):
                    raise _changed()
                return _view(row)
            if page.revision != cmd.revision:
                raise ConcurrencyConflictError(code="workdraft_revision")
            if cmd.action == "release":
                row = replace(row, state="released")
                await self.repo.save_tool_candidate(row, previous="registered")
                return _view(row)
        request = AdoptProgram.model_validate(row.intent)
        procedure = request.binding.procedure(row.registered)
        patch = await self.methods.prepare_studio_edit(
            self.owner,
            self.method_id,
            StudioEdit(
                revision=cmd.revision,
                elements={"procedure": procedure},
                confirm_paths=("element:procedure",),
                program_contract_digest=request.binding.contract_digest,
                program_access=request.binding.program_access,
            ),
        )
        async with self.repo.transaction():
            _, current, _ = await self._locked(cmd.revision, cmd.operation_id)
            if current != row:
                raise _changed()
            saved = await self.drafts.patch(self.owner, self.method_id, patch)
            row = replace(row, state="bound", bound_revision=saved["revision"])
            await self.repo.save_tool_candidate(row, previous="registered")
        return _view(row)
