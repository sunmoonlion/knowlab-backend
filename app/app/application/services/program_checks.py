"""Compare stored program evidence to the author's saved tool, without replay."""

from app.application.errors.exceptions import (
    BadGatewayError,
    ConcurrencyConflictError,
    NotFoundError,
)
from app.application.services.method_drafts import MethodDraftService
from app.domain.knowbots.formal_method import ToolProcedure
from app.domain.knowbots.formal_method_admission import FormalMethodDraft
from app.domain.knowbots.formal_method_execution import (
    FormalTestSuite,
    ProgramTrialPage,
)
from app.domain.knowbots.managed_capabilities_generated import SampleQuery


async def review_samples(
    methods,
    owner,
    method_id,
    revision,
    source_id,
    version,
    digest,
    older_baseline,
    older_candidate,
):
    """The tool author's saved binding determines the original version."""
    drafts = MethodDraftService(methods.repo)
    row, draft = await drafts.page(owner, method_id, revision, "tool")
    original = (
        draft.procedure.implementation
        if isinstance(draft.procedure, ToolProcedure)
        else None
    )
    if (
        not original
        or original.kind != "registered_script"
        or original.source != str(source_id)
        or not original.version.isascii()
        or not original.version.isdecimal()
        or not 1 <= len(original.version) <= 10
        or original.version.startswith("0")
        or int(original.version) > 2147483647
        or original.version == str(version)
    ):
        raise ConcurrencyConflictError(
            "Review the bound program", code="method_resource_changed"
        )
    query = SampleQuery(
        source_id=source_id,
        version=version,
        digest=digest,
        baseline_version=int(original.version),
        baseline_digest=original.digest,
        older_baseline=older_baseline,
        older_candidate=older_candidate,
    )
    comparison = await methods.runtimes.program_samples("knowbench", owner, query)
    current, saved = await drafts.page(owner, method_id, revision, "tool")
    if current.id != row.id or saved.procedure != draft.procedure:
        raise ConcurrencyConflictError(
            "Reopen the current draft", code="workdraft_revision"
        )
    return comparison.model_dump(mode="json")


def _view(record, suites, draft, revision):
    result = record.validation
    receipt = result.receipt
    cases = []
    if record.suite:
        digest, document = suites[result.run_id]
        suite = FormalTestSuite.model_validate(document)
        if digest != record.request_digest or suite.reference() != record.suite:
            raise ValueError("Different trial binding")
        cases = [
            dict(
                case_id=c.case_id,
                caller=c.caller,
                repetitions=c.repetitions,
                minimum_passes=c.minimum_passes,
            )
            for c in suite.cases
        ]
    matches = bool(
        draft
        and draft.source
        and record.revision == revision
        and str(record.source_id) == draft.source.source
        and str(record.version) == draft.source.version
        and record.source_digest == draft.source.fingerprint()
        and record.definition_digest == draft.definition.digest()
        and set(record.callers) == set(draft.allowed_callers)
    )
    return dict(
        run_id=str(result.run_id),
        submitted_at=record.submitted_at.isoformat(),
        revision=record.revision,
        source_id=str(record.source_id),
        version=record.version,
        matches=matches,
        status=result.status,
        cases=cases,
        suite=record.suite.model_dump(mode="json") if record.suite else None,
        request_digest=record.request_digest,
        checks=list(receipt.checks) if receipt else [],
        missing=list(result.missing_checks),
        uncovered=len(receipt.uncovered) if receipt else 0,
    )


async def review_program_checks(methods, owner, method_id, revision, after):
    drafts = MethodDraftService(methods.repo)
    row, studio = await drafts.page(owner, method_id, revision, "tool")
    if (
        not isinstance(studio.procedure, ToolProcedure)
        or studio.procedure.implementation.kind != "registered_script"
        or not row.request_id
        or not row.method_id
    ):
        raise NotFoundError("No program trial scope", code="method_draft_not_found")
    async with methods.repo.transaction():
        request = await methods.workdrafts._request(owner, str(row.request_id))

    raw = await methods.runtimes.program_checks(
        request.runtime, owner, request.id, row.method_id, row.id, after
    )
    try:
        page = ProgramTrialPage.model_validate(raw)
        if (page.owner_subject, page.request_id, page.method_id, page.workdraft_id) != (
            owner,
            request.id,
            row.method_id,
            row.id,
        ) or any(
            r.revision > revision or r.validation.run_id == after for r in page.rows
        ):
            raise ValueError("Different program history")
        runs = [r.validation.run_id for r in page.rows if r.suite]
        async with methods.repo.transaction():
            suites = await methods.repo.program_trial_suites(owner, request.id, runs)
        # Recheck the saved definition, provenance and source after the runtime
        # lookup. A matching receipt still confers no right to execute or freeze.
        current = await drafts.get(owner, method_id)
        if (current["revision"], current["workdraft_id"], current["request_id"]) != (
            revision,
            str(row.id),
            str(request.id),
        ):
            raise ConcurrencyConflictError(
                "Review the current revision", code="workdraft_revision"
            )
        saved = (
            FormalMethodDraft.model_validate(current["formal_method"])
            if (current["formal_method"] and current["provenance_verified"])
            else None
        )
        return dict(
            method_id=str(row.method_id),
            request_id=str(request.id),
            workdraft_id=str(row.id),
            revision=revision,
            after=str(page.after) if page.after else None,
            rows=[_view(record, suites, saved, revision) for record in page.rows],
        )
    except (ValueError, KeyError, TypeError) as exc:
        raise BadGatewayError(
            "Cannot verify the original program checks",
            code="formal_validation_invalid",
        ) from exc
