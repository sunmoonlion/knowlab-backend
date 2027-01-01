"""Formal incubation uses the existing workdraft and immutable method repository.

Runtime receipts are obtained over the authenticated service boundary. Neither
browser evidence IDs nor legacy expert test results confer formal admission.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from app.application.errors.exceptions import (
    BadGatewayError,
    BadRequestError,
    ConcurrencyConflictError,
    NotFoundError,
    ServiceUnavailableError,
)
from app.application.ports.knowbots import (
    KnowlabRepository,
    MethodVersionRecord,
    RuntimeTestClient,
    SourceCatalog,
)
from app.application.services.knowbot_service import parse_id
from app.application.services.knowbot_workdraft import (
    KnowbotWorkdraftService,
    parse_body,
)
from app.domain.classification import Filter
from app.domain.knowbots.delivery import output_findings
from app.domain.knowbots.formal_method import (
    FormalMethodDefinition,
    ImplementationRef,
    MethodRef,
    MethodVariantBinding,
    Orchestration,
    ToolProcedure,
    build_public_intake_mode,
    extract_public_contract,
)
from app.domain.knowbots.formal_method_admission import (
    CONTRACT,
    GOVERNANCE_CHECKS,
    FormalMethodRegistrationResult,
    FormalMethodSource,
    FormalMethodValidationReceipt,
    FormalMethodValidationRequest,
    FormalMethodValidationResult,
    FreezeFormalMethod,
    FrozenFormalMethod,
    ValidateFormalMethod,
)
from app.domain.knowbots.formal_method_compiler import (
    FrozenMethod,
    compile_method,
    implementation_kind,
)
from app.domain.knowbots.formal_method_execution import (
    EXECUTION_CONTRACT,
    BranchDelivery,
    DecideFormalExecution,
    ExecuteFormalMethod,
    FormalExecutionDecision,
    FormalMethodExecutionRequest,
    FormalMethodExecutionResult,
    FormalTestSuite,
    PrepareBranchReview,
    ReceiveBranch,
    ReviewFormalModels,
    TrialModelPreview,
    TrialModelReview,
)
from app.domain.knowbots.formal_method_plan import (
    expand_unique_plan,
    review_group,
    select_plan,
)
from app.domain.knowbots.program_binding import (
    editable_ports,
    has_program,
    managed_program_access,
    operation_ports,
    verify_direct_ports,
    verify_ports,
)
from app.domain.knowbots.program_binding import preview as preview_program
from app.domain.knowbots.workdraft import (
    orchestration_gaps,
)


def _allow_private_internal_leaf(record: MethodVersionRecord) -> bool:
    """Allow same-owner verified private internal leaves inside a public expert."""
    if record.provenance.get("visibility") != "private":
        return False
    if (record.definition.get("procedure") or {}).get("kind") != "direct":
        return False
    source = record.provenance.get("source")
    if not isinstance(source, dict) or source.get("kind") not in (
        "registered_script",
        "registered_instruction",
        "service_function",
    ):
        return False
    validation = record.provenance.get("validation") or {}
    return bool(
        isinstance(validation, dict)
        and validation.get("execution") is not None
        and GOVERNANCE_CHECKS <= set(validation.get("checks") or ())
    )


def admitted_definition(
    record: MethodVersionRecord, *, require_host: bool = False
) -> FormalMethodDefinition:
    """Old method versions remain history; they never become formal dependencies."""
    try:
        definition = FormalMethodDefinition.model_validate(record.definition)
        receipt = FormalMethodValidationReceipt.model_validate(
            record.provenance["validation"]
        )
        if require_host and (
            "host" not in record.provenance.get("allowed_callers", ["host"])
            or (
                receipt.execution
                and "host" not in (receipt.execution.validated_callers or ("host",))
            )
        ):
            raise BadRequestError(
                "Candidate lacks host qualification", code="formal_method_invalid"
            )
        if (
            definition.digest() != record.digest
            or receipt.definition_digest != record.digest
            or receipt.method_id != record.method_id
            or receipt.owner_subject != record.owner_subject
            or record.provenance.get("contract") != CONTRACT
        ):
            raise ValueError("Formal method identity mismatch")
        return definition
    except (ValueError, KeyError) as exc:
        raise ConcurrencyConflictError(
            "This version is not an admitted formal method",
            code="formal_method_unadmitted",
        ) from exc


if TYPE_CHECKING:
    from app.application.services.method_drafts import PatchMethodDraftIn, StudioEdit
    from app.domain.knowbots.formal_method import MethodDraftV2


def frozen_payload(frozen: MethodVersionRecord) -> FrozenFormalMethod:
    """Use one immutable identity for runtime registration and author revision."""
    return FrozenFormalMethod.model_validate(
        {
            "contract": "knowlab/frozen-formal-method/v1",
            "reference": {
                "method_id": str(frozen.method_id),
                "version": frozen.version,
                "digest": frozen.digest,
            },
            "owner_subject": frozen.owner_subject,
            "draft": {
                "definition": frozen.definition,
                "source": frozen.provenance["source"],
                "allowed_callers": frozen.provenance["allowed_callers"],
                **(
                    {"variant": frozen.provenance["variant"]}
                    if frozen.provenance.get("variant") is not None
                    else {}
                ),
            },
            "validation": frozen.provenance["validation"],
            "visibility": frozen.provenance["visibility"],
        }
    )


class ToolResources(SourceCatalog):
    operations: dict[str, str]


class FormalMethodService:
    def __init__(
        self, repo: KnowlabRepository, runtimes: RuntimeTestClient, market=None
    ):
        self.market = market
        self.repo = repo
        self.runtimes = runtimes
        self.workdrafts = KnowbotWorkdraftService(repo)

    async def get(
        self, owner: str, method_id: str, version: int
    ) -> MethodVersionRecord:
        found = await self.repo.method_version(parse_id(method_id, "method"), version)
        if found is None or found.owner_subject != owner:
            raise NotFoundError("No such formal method", code="method_not_found")
        admitted_definition(found)
        return found

    async def _collect_self_review(
        self, owner: str, rec: MethodVersionRecord, receipt, request
    ) -> tuple[dict[str, Any], list[str], FormalMethodDefinition]:
        ref_doc = {
            "method_id": str(rec.method_id),
            "version": rec.version,
            "digest": rec.digest,
        }
        review = await self.runtimes.formal_self_review(request.runtime, owner, ref_doc)
        if (
            not isinstance(review, dict)
            or review.get("owner_subject") != owner
            or review.get("reference") != ref_doc
            or type(review["reference"]["version"]) is not int
            or review.get("run_id") != str(receipt.run_id)
            or not isinstance(review.get("samples"), list)
            or not all(
                isinstance(s, dict)
                and isinstance(s.get("steps"), list)
                and s["steps"]
                and all(
                    isinstance(step, dict) and isinstance(step.get("artifact"), dict)
                    for step in s["steps"]
                )
                for s in review["samples"]
            )
        ):
            raise BadGatewayError("Invalid formal self-review response")
        samples = review["samples"]
        findings = set()
        if not samples or receipt.execution is None:
            findings.add("outputs_missing")
        for index, sample in enumerate(samples):
            findings.update(
                item["kind"] for item in output_findings(str(index), sample)
            )
        defn = FormalMethodDefinition.model_validate(rec.definition)
        return ref_doc, sorted(findings), defn

    async def list_for_self(self, owner: str, reference: MethodRef):
        if self.market is None:
            raise ServiceUnavailableError("KnowMart delivery is unavailable")
        requested_ref = reference.model_dump(mode="json")
        async with self.repo.transaction():
            record = await self.get(owner, str(reference.method_id), reference.version)
            if reference.digest != record.digest:
                raise ConcurrencyConflictError(
                    "Frozen version changed", code="formal_listing_conflict"
                )
            raw_variant = record.provenance.get("variant")
            if raw_variant is not None:
                vb = MethodVariantBinding.model_validate(raw_variant)
                parent_record = await self.get(
                    owner, str(vb.variant_of.method_id), vb.variant_of.version
                )
                if parent_record.digest != vb.variant_of.digest:
                    raise ConcurrencyConflictError(
                        "Parent tool version changed", code="formal_listing_conflict"
                    )
            else:
                parent_record = record
            parent_receipt = FormalMethodValidationReceipt.model_validate(
                parent_record.provenance["validation"]
            )
            parent_request = await self.workdrafts._request(
                owner, str(parent_receipt.request_id)
            )
            variant_bundle: list[tuple[MethodVersionRecord, Any, Any]] = []
            if parent_record.definition["procedure"]["kind"] == "direct":
                for vr in await self.repo.list_variants_of_method(
                    owner, parent_record.method_id, parent_record.version
                ):
                    admitted_definition(vr)
                    v_rcpt = FormalMethodValidationReceipt.model_validate(
                        vr.provenance["validation"]
                    )
                    v_req = await self.workdrafts._request(
                        owner, str(v_rcpt.request_id)
                    )
                    variant_bundle.append((vr, v_rcpt, v_req))

        parent_ref, parent_findings, parent_def = await self._collect_self_review(
            owner, parent_record, parent_receipt, parent_request
        )
        variant_payloads: list[dict[str, Any]] = []
        intake_modes = []
        for vr, v_rcpt, v_req in variant_bundle:
            v_ref, v_findings, v_def = await self._collect_self_review(
                owner, vr, v_rcpt, v_req
            )
            vb = MethodVariantBinding.model_validate(vr.provenance["variant"])
            intake_modes.append(
                build_public_intake_mode(
                    MethodRef.model_validate(v_ref),
                    v_def,
                    variant_kind=vb.variant_kind,
                    label=vb.label,
                )
            )
            v_decl = vr.definition["capability_declaration"]
            variant_payloads.append(
                {
                    "reference": v_ref,
                    "title": v_decl["title"],
                    "purpose": v_decl["purpose"],
                    "review_findings": v_findings,
                    "method_kind": "expert",
                    "public_contract": extract_public_contract(v_def).model_dump(
                        mode="json"
                    ),
                    "variant": vb.model_dump(mode="json"),
                }
            )

        declaration = parent_record.definition["capability_declaration"]
        public_contract = extract_public_contract(
            parent_def, intake_modes=tuple(intake_modes)
        ).model_dump(mode="json")
        market_doc: dict[str, Any] = {
            "owner_subject": owner,
            "reference": parent_ref,
            "title": declaration["title"],
            "purpose": declaration["purpose"],
            "review_findings": parent_findings,
            "method_kind": implementation_kind(
                parent_record.definition["procedure"]["kind"]
            ),
            "public_contract": public_contract,
        }
        if variant_payloads:
            market_doc["variants"] = variant_payloads
        result = await self.market.formal_self_listing(market_doc)
        if (
            not isinstance(result, dict)
            or result.get("reference") != parent_ref
            or type(result["reference"]["version"]) is not int
            or result.get("scope") != "self"
            or result.get("status")
            not in ("listed", "pending", "rejected", "withdrawn")
            or not isinstance(result.get("listing_id"), str)
        ):
            raise BadGatewayError("Invalid KnowMart listing receipt")
        try:
            listing_id = UUID(result["listing_id"])
        except ValueError as exc:
            raise BadGatewayError("Invalid KnowMart listing ID") from exc
        if requested_ref != parent_ref:
            matched_child = next(
                (
                    item
                    for item in (result.get("variants") or ())
                    if isinstance(item, dict) and item.get("reference") == requested_ref
                ),
                None,
            )
            if matched_child is not None and isinstance(
                matched_child.get("listing_id"), str
            ):
                return {
                    "listing_id": str(UUID(matched_child["listing_id"])),
                    "parent_listing_id": str(listing_id),
                    "scope": "self",
                    "reference": requested_ref,
                    "status": matched_child.get("status") or result["status"],
                }
        return {
            "listing_id": str(listing_id),
            "scope": "self",
            "reference": parent_ref,
            "status": result["status"],
        }

    async def planning_capabilities(self, owner: str, request_id: str):
        async with self.repo.transaction():
            request = await self.workdrafts._request(owner, request_id)
        return await self.runtimes.planning_capabilities(request.runtime)

    async def tool_resources(
        self, owner: str, method_id: str, revision: int, classification: Filter | None
    ) -> ToolResources:
        catalog, _ = await self._reviewed_resources(
            owner, method_id, revision, classification
        )
        return {
            **catalog,
            "operations": {
                str(i): src.fingerprint()
                for i, item in enumerate(catalog["items"])
                if (src := FormalMethodSource.model_validate(item)).kind == "mcp"
                and src.license_basis != "pending"
            },
        }

    async def tool_operation(
        self, owner: str, method_id: str, revision: int, reference: str
    ) -> dict[str, Any]:
        from app.application.services.method_drafts import MethodDraftService

        drafts = MethodDraftService(self.repo)
        await drafts.check_page(owner, method_id, revision, "tool")
        operation = await self.runtimes.operation_interface(
            "knowbench", owner, reference
        )
        prior = await drafts.check_page(owner, method_id, revision, "tool")
        try:
            suggested = editable_ports(operation_ports(operation, prior))
        except ValueError:
            suggested = None
        return {
            "source": operation.source.model_dump(mode="json"),
            "callers": list(operation.callers),
            "suggested": suggested,
        }

    async def _reviewed_resources(
        self, owner: str, method_id: str, revision: int, classification: Filter | None
    ) -> tuple[SourceCatalog, MethodDraftV2]:
        from app.application.services.method_drafts import MethodDraftService

        drafts = MethodDraftService(self.repo)
        await drafts.check_page(owner, method_id, revision, "tool")
        catalog = await self.runtimes.formal_method_sources(
            "knowbench", owner, classification
        )
        prior = await drafts.check_page(owner, method_id, revision, "tool")
        return catalog, prior

    async def tool_program(
        self,
        owner: str,
        method_id: str,
        revision: int,
        source_id: UUID,
        version: int,
        digest: str,
        entry: str,
    ) -> dict[str, Any]:
        from app.application.services.method_drafts import MethodDraftService

        drafts = MethodDraftService(self.repo)
        await drafts.check_page(owner, method_id, revision, "tool")
        program = await self.runtimes.program_interface(
            "knowbench", owner, source_id, version, digest, entry
        )
        draft = await drafts.check_page(owner, method_id, revision, "tool")
        return preview_program(program, draft)

    async def edit_from_studio(
        self, owner: str, method_id: str, body: StudioEdit
    ) -> dict[str, Any]:
        from app.application.services.method_drafts import MethodDraftService

        patch = await self.prepare_studio_edit(owner, method_id, body)
        if body.program_proposal_id:
            from app.application.services.program_reviews import ProgramReviews

            return await ProgramReviews(self).accept(
                owner,
                method_id,
                body.program_proposal_id,
                body.program_contract_digest,
                patch,
            )
        return await MethodDraftService(self.repo).patch(owner, method_id, patch)

    async def prepare_studio_edit(
        self, owner: str, method_id: str, body: StudioEdit
    ) -> PatchMethodDraftIn:
        """Recheck resources outside the transaction that saves the procedure."""
        from app.application.services.method_drafts import (
            MethodDraftService,
            PatchMethodDraftIn,
        )

        source = None
        drafts = MethodDraftService(self.repo)
        elements = dict(body.elements)
        confirmations = body.confirm_paths
        if "access_ceiling" in elements or "element:access_ceiling" in confirmations:
            prior = await drafts.check_page(owner, method_id, body.revision, None)
            if has_program(prior):
                raise BadRequestError(
                    "Review permissions with the program",
                    code="method_element_readonly",
                )
        if "unconfirmed_paths" in body.elements:
            raise BadRequestError(
                "Use confirmation paths", code="method_element_readonly"
            )
        if "procedure" in body.elements:
            if (
                set(body.elements) != {"procedure"}
                or set(body.confirm_paths) - {"element:procedure"}
                or body.allowed_callers is not None
            ):
                raise BadRequestError(
                    "Save only the current procedure", code="method_element_readonly"
                )
            procedure = body.elements["procedure"]
            if not isinstance(procedure, dict):
                raise BadRequestError(
                    "A procedure is required", code="formal_method_invalid"
                )
            if procedure.get("kind") == "direct":
                catalog, prior = await self._reviewed_resources(
                    owner, method_id, body.revision, None
                )
                source = self._resource_version(
                    procedure.get("implementation"), body.installation, catalog
                )
                if source.kind == "mcp":
                    if (
                        not body.operation_reference
                        or body.operation_reference != source.fingerprint()
                    ):
                        raise ConcurrencyConflictError(
                            "Review this operation", code="method_resource_changed"
                        )
                    operation = await self.runtimes.operation_interface(
                        "knowbench", owner, body.operation_reference
                    )
                    if operation.source != source or not operation.callers:
                        raise ConcurrencyConflictError(
                            "Review this operation", code="method_resource_changed"
                        )
                    try:
                        verify_ports(
                            operation_ports(operation, prior),
                            ToolProcedure.model_validate(procedure),
                        )
                    except ValueError as exc:
                        raise BadRequestError(
                            "Check the operation inputs and results",
                            code="method_resource_changed",
                        ) from exc
                if source.kind == "registered_script":
                    program = await self.runtimes.program_interface(
                        "knowbench",
                        owner,
                        UUID(source.source),
                        int(source.version),
                        source.digest,
                        source.entry,
                    )
                    if (
                        program.program_access is None
                        or program.program_access != body.program_access
                        or procedure["implementation"].get("requirement_ids")
                        != [program.program_access.requirement_id]
                        or (prior.access_ceiling and not managed_program_access(prior))
                        or program.entry != source.entry
                        or program.contract_digest != body.program_contract_digest
                    ):
                        raise ConcurrencyConflictError(
                            "Review the current program interface",
                            code="method_resource_changed",
                        )
                    elements["access_ceiling"] = [
                        program.program_access.model_dump(mode="json")
                    ]
                    confirmations += ("element:access_ceiling",)
                    try:
                        verify_direct_ports(program, procedure)
                    except ValueError as exc:
                        raise BadRequestError(
                            "Check the program inputs and results",
                            code="program_interface_mismatch",
                        ) from exc
                elif managed_program_access(prior):
                    elements["access_ceiling"] = []
            else:
                await drafts.check_page(owner, method_id, body.revision, "expert")
        elif "element:procedure" in body.confirm_paths:
            raise BadRequestError(
                "Review the procedure first", code="method_element_readonly"
            )
        if (body.program_contract_digest or body.program_access is not None) and (
            source is None or source.kind != "registered_script"
        ):
            raise BadRequestError(
                "Unexpected program contract", code="formal_method_invalid"
            )
        if body.operation_reference is not None and (
            source is None or source.kind != "mcp"
        ):
            raise BadRequestError("Unexpected operation", code="formal_method_invalid")
        if source is None and body.installation is not None:
            raise BadRequestError(
                "Unexpected installation", code="formal_method_invalid"
            )
        return PatchMethodDraftIn(
            revision=body.revision,
            elements=elements,
            confirm_paths=confirmations,
            allowed_callers=body.allowed_callers,
            source=source,
        )

    @staticmethod
    def _resource_version(
        implementation: object,
        installation: tuple[UUID, int] | None,
        catalog: SourceCatalog,
    ) -> FormalMethodSource:
        try:
            requested = ImplementationRef.model_validate(implementation)
        except ValueError as exc:
            raise BadRequestError(
                "Invalid implementation reference", code="formal_method_invalid"
            ) from exc
        matches = []
        for row in catalog["items"]:
            candidate = FormalMethodSource.model_validate(row)
            if (
                candidate.kind in ("registered_instruction", "skill_script")
                or candidate.license_basis == "pending"
            ):
                continue
            asset = (
                (candidate.asset_id, candidate.asset_revision)
                if candidate.asset_id is not None
                else None
            )
            if asset != installation or (candidate.lookup and asset is not None):
                continue
            if requested.matches(candidate):
                matches.append(candidate)
        if len(matches) != 1:
            raise ConcurrencyConflictError(
                "Select a currently available resource version",
                code="method_resource_changed",
            )
        return matches[0]

    async def test_suite(
        self, owner: str, request_id: str, suite_id: str, version: int
    ):
        async with self.repo.transaction():
            request = await self.workdrafts._request(owner, request_id)
            document = await self.repo.formal_test_suite(
                owner, request.id, parse_id(suite_id, "suite"), version
            )
        if document is None:
            raise NotFoundError("No such test suite", code="formal_suite_not_found")
        return FormalTestSuite.model_validate(document).model_dump(mode="json")

    @staticmethod
    def _execution_result(raw, *, run_id, request_id, method_id):
        try:
            result = FormalMethodExecutionResult.model_validate(raw)
            if (
                result.run_id != run_id
                or result.request_id != request_id
                or result.method_id != method_id
            ):
                raise ValueError("Execution belongs to another author request")
            return result
        except ValueError as exc:
            raise BadGatewayError(
                "Invalid formal execution response", code="formal_execution_invalid"
            ) from exc

    @staticmethod
    def _execution_cases(result: FormalMethodExecutionResult, suite: FormalTestSuite):
        cases = {case.case_id: case for case in suite.cases}
        if (
            result.program_charges
            and not any(row.program_trace for row in result.cases)
            and not all(case.input.program_excerpt for case in suite.cases)
        ):
            raise BadGatewayError(
                "Model-only usage is outside the frozen extraction suite",
                code="formal_execution_invalid",
            )
        passes = dict.fromkeys(cases, 0)
        for row in result.cases:
            case = cases.get(row.case_id)
            if (
                case is None
                or row.repetition > case.repetitions
                or row.caller != case.caller
                or (
                    row.program_trace is not None
                    and not row.program_trace.matches(case.input)
                )
                or (
                    case.input.program_excerpt
                    and row.status == "passed"
                    and not row.program_trace
                )
            ):
                raise BadGatewayError(
                    "Execution case differs from the frozen suite",
                    code="formal_execution_invalid",
                )
            if row.status not in {"passed", "failed"}:
                continue
            expected = case.expected
            indices = (
                list(range(len(expected.assertions)))
                if row.outcome == "succeeded"
                else []
            )
            correct = row.outcome == expected.outcome and (
                all(a.passed for a in row.assertions)
                if row.outcome == "succeeded"
                else row.rejection_code == expected.rejection_code
            )
            if [a.index for a in row.assertions] != indices or (
                row.status == "passed"
            ) != correct:
                raise BadGatewayError(
                    "Case verdict differs from its frozen assertions",
                    code="formal_execution_invalid",
                )
            passes[case.case_id] += int(correct)
        if result.status == "passed" and (
            len(result.cases) != sum(c.repetitions for c in suite.cases)
            or any(passes[c.case_id] < c.minimum_passes for c in suite.cases)
        ):
            raise BadGatewayError(
                "Execution did not meet its frozen thresholds",
                code="formal_execution_invalid",
            )

    async def _trial(self, owner, mid, command, shared):
        request, _, admission, _, _ = await self._prepare(
            owner,
            mid,
            ValidateFormalMethod(
                request_id=command.request_id,
                revision=command.revision,
                run_id=command.run_id,
            ),
            shared=shared,
        )
        try:
            payload = FormalMethodExecutionRequest.model_validate(
                {
                    **admission.model_dump(mode="json", by_alias=True),
                    "contract": EXECUTION_CONTRACT,
                    "execution": command.execution.freeze().model_dump(mode="json"),
                }
            )
        except ValueError as exc:
            raise BadRequestError(
                str(exc), code="formal_execution_unsupported"
            ) from exc
        return request, payload

    async def _review_trial(self, runtime, payload, choices):
        raw = await self.runtimes.review_formal_models(
            runtime, TrialModelReview(request=payload, choices=choices)
        )
        try:
            review = TrialModelPreview.model_validate(raw)
            if review.request_digest != payload.fingerprint() or (
                review.approval
                and review.approval.choices()
                != {
                    key: value.model_dump(mode="json") for key, value in choices.items()
                }
            ):
                raise ValueError("Different trial or model choices")
            return review
        except ValueError as exc:
            raise BadGatewayError(
                "Invalid trial model review", code="formal_execution_invalid"
            ) from exc

    async def preview_models(self, owner, method_id, command: ReviewFormalModels):
        mid = parse_id(method_id, "method")
        shared = await self._shared_dependencies(
            owner, command.request_id, command.revision
        )
        async with self.repo.transaction():
            request, payload = await self._trial(owner, mid, command, shared)
            if await self.repo.formal_trial_binding(command.run_id):
                raise ConcurrencyConflictError(
                    "Read the original trial", code="formal_run_conflict"
                )
        review = await self._review_trial(request.runtime, payload, command.choices)
        return review.model_dump(mode="json")

    @staticmethod
    def _confirmed(payload, selection, models):
        if (selection.basis if selection else None) != (
            models.basis if models else None
        ) or (
            selection
            and selection.model_dump(mode="json")["choices"] != models.choices()
        ):
            raise ConcurrencyConflictError(
                "Review current trial models and prices", code="trial_models_changed"
            )
        return payload.model_copy(
            update={
                "execution": payload.execution.model_copy(update={"models": models})
            }
        )

    async def execute(self, owner: str, method_id: str, command: ExecuteFormalMethod):
        mid = parse_id(method_id, "method")
        shared = await self._shared_dependencies(
            owner, command.request_id, command.revision
        )
        async with self.repo.transaction():
            request, proposed = await self._trial(owner, mid, command, shared)
            existing = await self.repo.formal_trial_binding(command.run_id)
        selection = command.selection
        if not existing:
            models = None
            if (
                selection
                or proposed.execution.model_probe
                or isinstance(proposed.draft.definition.procedure, Orchestration)
                or (proposed.draft.source and proposed.draft.source.is_instruction)
            ):
                review = await self._review_trial(
                    request.runtime, proposed, selection.choices if selection else {}
                )
                if review.issues:
                    raise ConcurrencyConflictError(
                        "Check model availability and case budgets",
                        code="trial_models_changed",
                    )
                models = review.approval
            payload = self._confirmed(proposed, selection, models)
            async with self.repo.transaction():
                # The runtime lookup is outside the draft lock. Recheck before freezing.
                locked, current = await self._trial(owner, mid, command, shared)
                if current != proposed or locked.runtime != request.runtime:
                    raise ConcurrencyConflictError(
                        "Review the changed draft", code="formal_run_conflict"
                    )
                existing = await self.repo.formal_trial_binding(command.run_id)
                if not existing:
                    suite = payload.execution.suite
                    await self.repo.freeze_formal_test_suite(
                        owner, request.id, suite.model_dump(mode="json")
                    )
                    await self.repo.bind_formal_trial(
                        payload.run_id,
                        payload.fingerprint(),
                        suite.suite_id,
                        suite.version,
                    )
        if existing:
            # A bound id may already have reached the runner. Only read its receipt.
            original = await self.execution(
                owner, method_id, str(request.id), str(command.run_id)
            )
            result = FormalMethodExecutionResult.model_validate(original)
            submitted = self._confirmed(proposed, selection, result.models)
            if submitted.fingerprint() != result.request_digest:
                raise ConcurrencyConflictError(
                    "Trial id already used", code="formal_run_conflict"
                )
            return original
        raw = await self.runtimes.submit_formal_method_execution(
            request.runtime, payload
        )
        result = self._execution_result(
            raw, run_id=payload.run_id, request_id=request.id, method_id=mid
        )
        if (
            result.models != payload.execution.models
            or result.request_digest != payload.fingerprint()
            or result.suite != payload.execution.suite.reference()
        ):
            raise BadGatewayError(
                "Execution changed the frozen test request",
                code="formal_execution_invalid",
            )
        if result.admission.receipt:
            self._receipt(payload.admission_request(), result.admission)
        for row in result.cases:
            if row.task_id and {f.call_id for f in row.program_files} != {
                ref.call_id
                for ref in payload.execution.files_for(row.case_id, row.repetition)
            }:
                raise BadGatewayError(
                    "Program files differ from the submitted assignment",
                    code="formal_execution_invalid",
                )
        self._execution_cases(result, payload.execution.suite)
        return result.model_dump(mode="json")

    async def execution(self, owner: str, method_id: str, request_id: str, run_id: str):
        async with self.repo.transaction():
            request = await self.workdrafts._request(owner, request_id)
        rid, mid = parse_id(run_id, "execution"), parse_id(method_id, "method")
        result = self._execution_result(
            await self.runtimes.formal_method_execution(
                request.runtime, owner, str(rid)
            ),
            run_id=rid,
            request_id=request.id,
            method_id=mid,
        )
        return await self._bound_execution(owner, request, result)

    async def _bound_execution(self, owner, request, result):
        async with self.repo.transaction():
            binding = await self.repo.formal_trial_binding(result.run_id)
            if binding != (
                result.request_digest,
                result.suite.suite_id,
                result.suite.version,
            ):
                raise BadGatewayError(
                    "Execution differs from the submitted trial. "
                    "Check the original trial receipt.",
                    code="formal_execution_invalid",
                )
            suite = await self.repo.formal_test_suite(
                owner, request.id, result.suite.suite_id, result.suite.version
            )
        if suite is None or suite["digest"] != result.suite.digest:
            raise BadGatewayError(
                "Execution test suite is not frozen by this author",
                code="formal_execution_invalid",
            )
        self._execution_cases(result, FormalTestSuite.model_validate(suite))
        return result.model_dump(mode="json")

    async def receive_trial_branch(
        self, owner: str, method_id: str, run_id: str, command: ReceiveBranch
    ):
        current = FormalMethodExecutionResult.model_validate(
            await self.execution(owner, method_id, str(command.request_id), run_id)
        )
        report = next(
            (
                c.partial or c.verified_steps
                for c in current.cases
                if (c.case_id, c.repetition) == (command.case_id, command.repetition)
            ),
            None,
        )
        if (
            not report
            or current.status not in ("failed", "cancelled", "passed")
            or report.scope_digest != command.scope_digest
        ):
            raise ConcurrencyConflictError(
                "Partial delivery differs from the reviewed case",
                code="partial_scope_changed",
            )
        step = next((s for s in report.steps if s.step == command.step), None)
        if not step or step.state != "accepted" or not step.artifact:
            raise BadRequestError(
                "This step has no verified output", code="partial_output_missing"
            )
        async with self.repo.transaction():
            request = await self.workdrafts._request(owner, str(command.request_id))
        scope = set(ReceiveBranch.model_fields)
        if isinstance(command, PrepareBranchReview):
            if command.step not in report.received or command.artifact != step.artifact:
                raise ConcurrencyConflictError(
                    "Reopen the accepted artifact before review",
                    code="review_scope_changed",
                )
            selected = set(command.criteria.outputs)
            if command.criteria.comparison:
                selected.add(command.criteria.comparison.assessment_output)
            if not selected.issubset(step.artifact.output_names):
                raise BadRequestError(
                    "Unknown review output", code="review_output_missing"
                )
            raw = await self.runtimes.prepare_trial_review(
                request.runtime, owner, run_id, command
            )
        else:
            raw = await self.runtimes.receive_trial_branch(
                request.runtime, owner, run_id, command
            )
        try:
            result = BranchDelivery.model_validate(raw)
            if (
                result.method_id != current.method_id
                or result.run_id != current.run_id
                or result.artifact != step.artifact
                or result.model_dump(include=scope) != command.model_dump(include=scope)
                or (
                    isinstance(command, PrepareBranchReview)
                    and (
                        not result.review or result.review.criteria != command.criteria
                    )
                )
            ):
                raise ValueError("Different partial scope or artifact")
        except ValueError as exc:
            raise BadGatewayError(
                "Invalid branch delivery receipt", code="formal_execution_invalid"
            ) from exc
        return result.model_dump(mode="json")

    async def cancel_execution(
        self, owner: str, method_id: str, request_id: str, run_id: str
    ):
        # Resolve the immutable run through this author/name/method before mutation.
        await self.execution(owner, method_id, request_id, run_id)
        async with self.repo.transaction():
            request = await self.workdrafts._request(owner, request_id)
        raw = await self.runtimes.cancel_formal_method_execution(
            request.runtime, owner, run_id
        )
        result = self._execution_result(
            raw,
            run_id=parse_id(run_id, "execution"),
            request_id=request.id,
            method_id=parse_id(method_id, "method"),
        )
        return await self._bound_execution(owner, request, result)

    async def decide_execution(
        self,
        owner: str,
        method_id: str,
        run_id: str,
        call_id: str,
        command: DecideFormalExecution,
    ):
        current = FormalMethodExecutionResult.model_validate(
            await self.execution(owner, method_id, str(command.request_id), run_id)
        )
        cid = parse_id(call_id, "call")
        action = next((a for a in current.actions if a.call_id == cid), None)
        if (
            action is None
            or action.expires_at <= datetime.now(UTC)
            or command.decision not in action.decisions
            or not action.same_request(command)
        ):
            raise ConcurrencyConflictError(
                "Approval no longer matches this execution",
                code="formal_execution_action_stale",
            )
        async with self.repo.transaction():
            request = await self.workdrafts._request(owner, str(command.request_id))
        decision = FormalExecutionDecision.model_validate(
            {
                **command.model_dump(mode="json", exclude={"request_id"}),
                "owner_subject": owner,
            }
        )
        raw = await self.runtimes.decide_formal_method_execution(
            request.runtime, run_id, str(cid), decision
        )
        result = self._execution_result(
            raw,
            run_id=current.run_id,
            request_id=request.id,
            method_id=current.method_id,
        )
        return await self._bound_execution(owner, request, result)

    async def _incubation_basis(self, owner, request_id):
        if request_id is None:
            return "knowbench", None
        async with self.repo.transaction():
            request, saved = await self.workdrafts.get(owner, request_id)
            draft = parse_body(saved.body).formal_method if saved else None
        declaration = (
            draft.definition.capability_declaration.model_dump(mode="json")
            if draft
            else None
        )
        return request.runtime, declaration

    async def listing(self, owner: str, *, limit: int, offset: int, request_id=None):
        if not 1 <= limit <= 100 or offset < 0:
            raise BadRequestError("Invalid method page", code="method_page")
        runtime, declaration = await self._incubation_basis(owner, request_id)
        rows = await self.runtimes.method_skill_center_incubation_methods(
            runtime, owner, limit=limit, offset=offset, declaration=declaration
        )
        return [
            row for row in rows if not (isinstance(row, dict) and row.get("variant"))
        ]

    async def _registered(self, runtime: str, owner: str, reference: MethodRef) -> bool:
        raw = await self.runtimes.formal_method_registration(
            runtime, owner, str(reference.method_id), reference.version
        )
        if raw is None:
            return False
        try:
            result = FormalMethodRegistrationResult.model_validate(raw)
            if result.reference != reference or result.owner_subject != owner:
                raise ValueError("Different registered method")
        except ValueError as exc:
            raise BadGatewayError(
                "Invalid method registration response",
                code="formal_registration_invalid",
            ) from exc
        return True

    async def select_incubation_binding(
        self, owner, request_id, reference, asset_id, revision
    ):
        async with self.repo.transaction():
            request = await self.workdrafts._request(owner, request_id)
        expected = {
            "reference": reference.model_dump(mode="json"),
            "asset_id": str(asset_id),
            "revision": revision,
        }
        receipt = await self.runtimes.select_incubation_binding(
            request.runtime, {"subject": owner, **expected}
        )
        if receipt != expected:
            raise BadGatewayError("Different incubation binding receipt")
        return expected

    async def shared_tools(self, owner, request_id, *, after=None):
        runtime, declaration = await self._incubation_basis(owner, request_id)
        page = await self._shared_tools(
            runtime, owner, after=after, declaration=declaration
        )
        for item in page["items"]:
            item.pop("definition")
        return page

    async def _shared_tools(
        self, runtime, owner, *, reference=None, after=None, declaration=None, goal=None
    ):
        from app.domain.knowbots.incubation_tools import SharedToolsPage

        raw = await self.runtimes.incubation_tool_versions(
            runtime,
            owner,
            reference=reference,
            after=after,
            declaration=declaration,
            **({"goal": goal} if goal else {}),
        )
        try:
            page = SharedToolsPage.model_validate(raw)
            if after and page.next and page.next <= UUID(str(after)):
                raise ValueError("Incubation directory cursor did not advance")
            if any(
                (reference is None) != (item.definition is None)
                or (reference and item.reference != reference)
                for item in page.items
            ) or (reference and (page.next or len(page.items) > 1)):
                raise ValueError("Unexpected incubation receipt")
        except ValueError as exc:
            raise BadGatewayError("Invalid incubation tool response") from exc
        return page.model_dump(mode="json", by_alias=True, exclude_none=False)

    async def _shared_dependencies(self, owner, request_id, revision, definition=None):
        missing = set()
        async with self.repo.transaction():
            request, current = await self.workdrafts.get(owner, str(request_id))
            if revision != (current.revision if current else 0):
                raise ConcurrencyConflictError(
                    "Draft revision changed", code="workdraft_revision"
                )
            if definition is None:
                draft = parse_body(current.body).formal_method if current else None
                definition = draft.definition if draft else None
            if definition and isinstance(definition.procedure, Orchestration):
                await self._dependencies(owner, definition, shared={}, missing=missing)
        shared = {}
        for ref in sorted(missing, key=lambda r: (r.method_id, r.version, r.digest)):
            page = await self._shared_tools(request.runtime, owner, reference=ref)
            if not page["items"] or not page["items"][0]["selected"]:
                raise NotFoundError(
                    "Incubation tool unavailable", code="method_not_found"
                )
            shared[ref] = FormalMethodDefinition.model_validate(
                page["items"][0]["definition"]
            )
        return shared

    async def _dependencies(
        self,
        owner: str,
        definition: FormalMethodDefinition,
        *,
        shared,
        missing=None,
        public=False,
    ):
        require_host = (
            isinstance(definition.procedure, Orchestration)
            and definition.procedure.has_candidate_choice
        )
        resolved: dict[tuple[UUID, int], FrozenMethod] = {}
        owned: list[MethodRef] = []

        async def visit(current: FormalMethodDefinition, depth: int):
            if depth > 16 or len(resolved) > 1000:
                raise BadRequestError(
                    "Method dependency limit", code="formal_method_invalid"
                )
            if not isinstance(current.procedure, Orchestration):
                return
            for step in current.procedure.steps:
                for ref in step.candidates:
                    key = (ref.method_id, ref.version)
                    if key in resolved:
                        if resolved[key].reference != ref:
                            raise BadRequestError(
                                "Conflicting dependency digest",
                                code="formal_method_invalid",
                            )
                        continue
                    record = await self.repo.method_version(ref.method_id, ref.version)
                    if public and (
                        record is None
                        or record.owner_subject != owner
                        or (
                            record.provenance.get("visibility") != "public"
                            and not _allow_private_internal_leaf(record)
                        )
                    ):
                        raise BadRequestError(
                            "Public dependencies must belong to the expert author",
                            code="formal_delivery_denied",
                        )
                    if record is not None and record.owner_subject == owner:
                        if record.digest != ref.digest:
                            raise ConcurrencyConflictError(
                                "Method digest changed", code="method_integrity"
                            )
                        if record.provenance.get("variant") is not None:
                            raise BadRequestError(
                                "Derived invocation variants cannot be referenced "
                                "as orchestration steps",
                                code="formal_variant_step_forbidden",
                            )
                        child = admitted_definition(record, require_host=require_host)
                        owned.append(ref)
                        is_variant = False
                    else:
                        if missing is not None:
                            missing.add(ref)
                            if len(missing) + len(resolved) > 1000:
                                raise BadRequestError(
                                    "Method dependency limit",
                                    code="formal_method_invalid",
                                )
                            continue
                        child = shared.get(ref)
                        if child is None:
                            raise NotFoundError(
                                "No such dependency", code="method_not_found"
                            )
                        is_variant = False
                    resolved[key] = FrozenMethod(ref, child, is_variant=is_variant)
                    await visit(child, depth + 1)

        await visit(definition, 0)
        return resolved, owned

    async def _prepare(
        self,
        owner: str,
        method_id: UUID,
        command: ValidateFormalMethod,
        *,
        shared,
        public=False,
    ):
        method_owner = await self.repo.method_owner(method_id)
        if method_owner is not None and method_owner != owner:
            raise NotFoundError("No such method", code="method_not_found")
        request = await self.workdrafts._request(owner, str(command.request_id))
        current = await self.workdrafts.locked(request, command.revision)
        body = parse_body(current.body)
        draft = body.formal_method
        if current.draft_contract is None:
            raise BadRequestError(
                "A studio draft is required", code="formal_method_invalid"
            )
        from app.application.services.method_drafts import MethodDraftService
        from app.domain.knowbots.formal_method import MethodDraftV2

        try:
            studio = MethodDraftV2.model_validate(current.draft_contract)
            canonical = studio.to_definition()
        except ValueError as exc:
            raise BadRequestError(
                "Confirm and complete the current draft",
                code="formal_method_invalid",
            ) from exc
        if draft is None:
            raise BadRequestError(
                "Save a formal method definition first", code="formal_method_missing"
            )
        if (
            current.method_id != method_id
            or canonical.digest() != draft.definition.digest()
            or studio.variant != draft.variant
        ):
            raise BadRequestError(
                "The method does not match the current studio draft",
                code="formal_method_invalid",
            )
        problems = await MethodDraftService(self.repo).verify_provenance(
            current, owner, studio
        )
        if problems:
            raise BadRequestError(
                "Confirm the author's definition and source first",
                code="method_source_invalid",
            )
        resolved, owned = await self._dependencies(
            owner, draft.definition, shared=shared, public=public
        )
        if review_group(draft.definition.procedure):
            try:
                expand_unique_plan(
                    method_id, select_plan(draft.definition, {}), resolved
                )
            except ValueError as exc:
                raise ConcurrencyConflictError(
                    str(exc), code="runtime_capability_gap"
                ) from exc
        try:
            compiled = compile_method(
                method_id, draft.definition, resolved, variant=draft.variant
            )
        except ValueError as exc:
            raise BadRequestError(str(exc), code="formal_method_invalid") from exc
        payload = FormalMethodValidationRequest(
            contract=CONTRACT,
            run_id=command.run_id,
            owner_subject=owner,
            request_id=request.id,
            workdraft_id=current.id,
            revision=current.revision,
            method_id=method_id,
            draft=draft,
            dependencies=compiled.dependencies,
        )
        return request, current, payload, compiled, owned

    @staticmethod
    def _result(raw: Any, run_id: UUID) -> FormalMethodValidationResult:
        try:
            result = FormalMethodValidationResult.model_validate(raw)
            if result.run_id != run_id:
                raise ValueError("Different validation run")
            return result
        except ValueError as exc:
            raise BadGatewayError(
                "Invalid formal method validation response",
                code="formal_validation_invalid",
            ) from exc

    @staticmethod
    def _receipt(
        payload: FormalMethodValidationRequest, result: FormalMethodValidationResult
    ):
        receipt = result.receipt
        if receipt is None:
            raise ConcurrencyConflictError(
                "Method validation is not complete", code="formal_validation_pending"
            )
        source_digest = (
            payload.draft.source.fingerprint() if payload.draft.source else None
        )
        if (
            any(
                getattr(receipt, key) != getattr(payload, key)
                for key in (
                    "run_id",
                    "owner_subject",
                    "request_id",
                    "workdraft_id",
                    "revision",
                    "method_id",
                )
            )
            or receipt.definition_digest != payload.draft.definition.digest()
            or receipt.source_digest != source_digest
            or set(receipt.dependencies) != set(payload.dependencies)
            or "model" in payload.draft.allowed_callers
            and receipt.execution is None
            or receipt.execution is not None
            and not receipt.execution.covers_callers(payload.draft.allowed_callers)
        ):
            raise ConcurrencyConflictError(
                "Validation refers to another definition or source revision",
                code="formal_validation_stale",
            )
        return receipt

    async def validate(self, owner: str, method_id: str, command: ValidateFormalMethod):
        shared = await self._shared_dependencies(
            owner, command.request_id, command.revision
        )
        async with self.repo.transaction():
            request, _, payload, _, owned = await self._prepare(
                owner, parse_id(method_id, "method"), command, shared=shared
            )
        # _dependencies already resolved shared versions under live grants.
        # Registration by subject covers only the dependencies this author owns.
        for reference in owned:
            if not await self._registered(request.runtime, owner, reference):
                raise ConcurrencyConflictError(
                    "A dependency is frozen locally but not registered for execution",
                    code="formal_method_unregistered",
                )
        raw = await self.runtimes.submit_formal_method_validation(
            request.runtime, payload
        )
        result = self._result(raw, command.run_id)
        if result.receipt is not None:
            self._receipt(payload, result)
        return result.model_dump(mode="json")

    async def validation(
        self, owner: str, method_id: str, request_id: str, run_id: str
    ):
        async with self.repo.transaction():
            request = await self.workdrafts._request(owner, request_id)
        rid = parse_id(run_id, "validation")
        result = self._result(
            await self.runtimes.formal_method_validation(
                request.runtime, owner, str(rid)
            ),
            rid,
        )
        if result.receipt is not None and (
            result.receipt.owner_subject != owner
            or result.receipt.request_id != request.id
            or result.receipt.method_id != parse_id(method_id, "method")
        ):
            raise NotFoundError(
                "No such validation", code="formal_validation_not_found"
            )
        return result.model_dump(mode="json")

    async def freeze(
        self, owner: str, method_id: str, version: int, command: FreezeFormalMethod
    ):
        mid = parse_id(method_id, "method")
        async with self.repo.transaction():
            request = await self.workdrafts._request(owner, str(command.request_id))
            frozen = await self.repo.method_version(mid, version)
            if frozen is not None:
                if frozen.owner_subject != owner:
                    raise NotFoundError("No such method", code="method_not_found")
                admitted_definition(frozen)
                if frozen.command_digest != command.digest():
                    raise ConcurrencyConflictError(
                        "Version already records another freeze",
                        code="method_version_conflict",
                    )
            else:
                # Reject unsupported graphs before asking the runtime for evidence.
                # _prepare checks this same immutable revision again before writing.
                current = await self.workdrafts.locked(request, command.revision)
                if orchestration_gaps(current.body):
                    raise ConcurrencyConflictError(
                        "The runner lacks a required orchestration primitive",
                        code="runtime_capability_gap",
                    )
        if frozen is None:
            frozen = await self._freeze_version(owner, method_id, version, command)
        # Freeze commits before registration. Retrying the same command sends
        # this exact stored snapshot, even if the workdraft has since changed.
        payload = frozen_payload(frozen)
        raw = await self.runtimes.register_formal_method(request.runtime, payload)
        try:
            registered = FormalMethodRegistrationResult.model_validate(raw)
            if (
                registered.reference != payload.reference
                or registered.owner_subject != owner
            ):
                raise ValueError("Different registered method")
        except ValueError as exc:
            raise BadGatewayError(
                "Invalid formal method registration response",
                code="formal_registration_invalid",
            ) from exc
        return frozen

    async def _freeze_version(
        self, owner: str, method_id: str, version: int, command: FreezeFormalMethod
    ):
        mid = parse_id(method_id, "method")
        async with self.repo.transaction():
            request = await self.workdrafts._request(owner, str(command.request_id))
        result = self._result(
            await self.runtimes.formal_method_validation(
                request.runtime, owner, str(command.run_id)
            ),
            command.run_id,
        )
        if result.receipt is not None and result.receipt.execution is not None:
            execution = FormalMethodExecutionResult.model_validate(
                await self.execution(
                    owner, method_id, str(command.request_id), str(command.run_id)
                )
            )
            if execution.admission.receipt != result.receipt:
                raise ConcurrencyConflictError(
                    "Execution receipt changed", code="formal_validation_stale"
                )
        async with self.repo.transaction():
            already_frozen = await self.repo.method_version(mid, version)
        shared = (
            {}
            if already_frozen
            else await self._shared_dependencies(
                owner, command.request_id, command.revision
            )
        )
        async with self.repo.transaction():
            await self.repo.lock_method(mid)
            have_owner = await self.repo.method_owner(mid)
            if have_owner is not None and have_owner != owner:
                raise NotFoundError("No such method", code="method_not_found")
            existing = await self.repo.method_version(mid, version)
            if existing is not None:
                admitted_definition(existing)
                if existing.command_digest != command.digest():
                    raise ConcurrencyConflictError(
                        "Version already records another freeze",
                        code="method_version_conflict",
                    )
                return existing
            head = await self.repo.method_head(mid)
            if version != head + 1:
                raise ConcurrencyConflictError(
                    "Freeze the next method version", code="method_version_conflict"
                )
            if head:
                await self.get(owner, method_id, head)
            request, current, payload, compiled, _ = await self._prepare(
                owner,
                mid,
                ValidateFormalMethod(
                    request_id=command.request_id,
                    revision=command.revision,
                    run_id=command.run_id,
                ),
                shared=shared,
                public=command.visibility == "public",
            )
            receipt = self._receipt(payload, result)
            source = payload.draft.source
            if (
                payload.draft.definition.capability_declaration.conditions
                and receipt.execution is None
            ):
                raise BadRequestError(
                    "Conditional delivery promises require execution evidence",
                    code="formal_promise_trial_required",
                )
            if (
                source
                and source.kind in ("registered_script", "service_function")
                and (command.visibility != "private" or receipt.execution is None)
            ):
                raise BadRequestError(
                    "This source requires a private freeze with trial evidence",
                    code="formal_function_trial_required"
                    if source.kind == "service_function"
                    else "formal_script_trial_required",
                )
            if (
                source
                and source.is_instruction
                and (command.visibility != "private" or receipt.execution is None)
            ):
                raise BadRequestError(
                    "Instruction methods require a private freeze with trial evidence",
                    code="formal_instruction_trial_required",
                )
            if command.visibility == "public" and (
                receipt.uncovered or "business" not in receipt.checks
            ):
                raise BadRequestError(
                    "Public methods require complete declared coverage",
                    code="formal_validation_uncovered",
                )
            if (
                command.visibility == "public"
                and source
                and source.kind in ("skill_instruction", "skill_script")
                and source.delivery_terms is None
            ):
                raise BadRequestError(
                    "The Skill lacks reviewed delivery terms",
                    code="formal_delivery_denied",
                )
            if command.visibility == "public" and receipt.execution is None:
                raise BadRequestError(
                    "Public candidates require runtime execution evidence",
                    code="formal_execution_required",
                )
            if payload.draft.variant is not None and receipt.execution is None:
                raise BadRequestError(
                    "Invocation variants require runtime execution evidence",
                    code="formal_execution_required",
                )
            provenance = {
                **(
                    {"studio_draft": current.draft_contract}
                    if current.draft_contract
                    else {}
                ),
                **(
                    {"variant": payload.draft.variant.model_dump(mode="json")}
                    if payload.draft.variant is not None
                    else {}
                ),
                "contract": CONTRACT,
                "source": payload.draft.source.model_dump(mode="json")
                if payload.draft.source
                else None,
                "allowed_callers": list(payload.draft.allowed_callers),
                "validation": receipt.model_dump(mode="json"),
                "visibility": command.visibility,
                "method_kind": compiled.method_kind,
                "dispatch": compiled.dispatch,
                "dependencies": [
                    ref.model_dump(mode="json") for ref in compiled.dependencies
                ],
                "interfaces": compiled.interfaces,
                "confirmed_by": owner,
                "workdraft_id": str(current.id),
                "revision": current.revision,
            }
            if have_owner is None:
                await self.repo.create_method(mid, owner)
            await self.repo.insert_method_version(
                method_id=mid,
                version=version,
                digest=compiled.definition_digest,
                command_digest=command.digest(),
                definition=payload.draft.definition.document(),
                provenance=provenance,
                source_workdraft_id=current.id,
            )
            frozen = await self.repo.method_version(mid, version)
            assert frozen is not None
            return frozen
