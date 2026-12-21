"""Studio history reads frozen author tests without scheduling a new run."""

from uuid import uuid4

import pytest

from app.application.errors.exceptions import ConcurrencyConflictError, NotFoundError
from app.infrastructure.repositories.knowbots import SqlKnowlabRepository
from tests.test_formal_method_service import OWNER
from tests.test_knowbot_repository_db import db as db


@pytest.mark.asyncio
async def test_comparison_derives_baseline_from_saved_tool(db, monkeypatch):
    from uuid import UUID

    from app.application.services.method_drafts import MethodDraftService
    from app.application.services.program_checks import review_samples
    from app.domain.knowbots.formal_method import ToolProcedure
    from app.domain.knowbots.managed_capabilities_generated import SampleComparison
    from tests.test_formal_method_execution import prepared as prepare_execution

    async with db() as session:
        repo = SqlKnowlabRepository(session)
        _, runtime, service, mid, command = await prepare_execution(
            repo, carrier="registered_script"
        )
        draft = await MethodDraftService(repo).check_page(
            OWNER, str(mid), command.revision, "tool"
        )
        assert isinstance(draft.procedure, ToolProcedure)
        original = draft.procedure.implementation
        seen = []

        async def compare(engine, owner, query):
            assert engine == "knowbench" and owner == OWNER
            assert query.baseline_digest == original.digest
            assert query.baseline_version == int(original.version)
            seen.append(query)
            return SampleComparison(
                query=query,
                baseline=None,
                candidate=None,
                same_inputs=None,
                same_environment=None,
                same_expectations=None,
                same_outputs=None,
            )

        monkeypatch.setattr(runtime, "program_samples", compare, raising=False)

        source_id = UUID(original.source)

        async def read(subject=OWNER, rev=command.revision, source=source_id):
            return await review_samples(
                service,
                subject,
                str(mid),
                rev,
                source,
                int(original.version) + 1,
                "sha256:" + "a" * 64,
                None,
                None,
            )

        with pytest.raises(NotFoundError):
            await read(subject="not-the-author")
        with pytest.raises(ConcurrencyConflictError):
            await read(rev=command.revision + 1)
        with pytest.raises(ConcurrencyConflictError):
            await read(source=uuid4())
        assert not seen
        assert (await read())["candidate"] is None
        assert len(seen) == 1 and not runtime.submitted


@pytest.mark.asyncio
async def test_program_history_rechecks_the_author_suite_and_revision(db, monkeypatch):
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock

    from app.application.errors.exceptions import BadGatewayError
    from app.application.services.program_checks import review_program_checks
    from tests.test_formal_method_execution import prepared as prepare_execution

    async with db() as session:
        repo = SqlKnowlabRepository(session)
        _, runtime, service, mid, command = await prepare_execution(
            repo, carrier="registered_script"
        )
        await service.execute(OWNER, str(mid), command)
        payload = runtime.submitted[command.run_id]
        assert payload.draft.source
        record: dict = dict(
            submitted_at=datetime.now(UTC),
            revision=command.revision,
            source_id=payload.draft.source.source,
            version=int(payload.draft.source.version),
            source_digest=payload.draft.source.fingerprint(),
            definition_digest=payload.draft.definition.digest(),
            callers=payload.draft.allowed_callers,
            request_digest=payload.fingerprint(),
            suite=payload.execution.suite.reference(),
            validation=dict(
                contract="knowlab/formal-method-validation/v1",
                run_id=command.run_id,
                status="pending",
                receipt=None,
                missing_checks=["outcome"],
                details=[],
            ),
        )
        page = dict(
            owner_subject=OWNER,
            method_id=mid,
            request_id=command.request_id,
            workdraft_id=payload.workdraft_id,
            after=None,
            rows=[record],
        )
        lookup = AsyncMock(return_value=page)
        monkeypatch.setattr(runtime, "program_checks", lookup, raising=False)

        async def read(owner=OWNER, revision=command.revision):
            return await review_program_checks(service, owner, str(mid), revision, None)

        with pytest.raises(NotFoundError):
            await read("other")
        with pytest.raises(ConcurrencyConflictError):
            await read(revision=command.revision - 1)
        lookup.assert_not_called()
        result = await read()
        (item,) = result["rows"]
        assert item["matches"] and item["status"] == "pending"
        assert item["cases"][0]["case_id"] == payload.execution.suite.cases[0].case_id
        assert "program_excerpt" not in str(result) and "assertions" not in str(result)
        record["revision"] -= 1
        assert not (await read())["rows"][0]["matches"]
        record["revision"] += 1
        for name in ("method_id", "workdraft_id", "request_id", "owner_subject"):
            lookup.return_value = {**page, name: str(uuid4())}
            with pytest.raises(BadGatewayError):
                await read()
        lookup.return_value = page
        record["request_digest"] = "sha256:" + "a" * 64
        with pytest.raises(BadGatewayError):
            await read()
        assert runtime.calls == 1
