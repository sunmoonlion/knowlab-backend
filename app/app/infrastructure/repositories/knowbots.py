"""创意到专家的 PostgreSQL 实现（SDD 0027、0037）。

一个实例对应一次请求的数据库会话；transaction 可嵌套，最外层提交、出错回滚。
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Collection, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime
from typing import Any, cast

from sqlalchemy import case, func, null, or_, select, text, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import ConcurrencyConflictError, NotFoundError
from app.application.ports.knowbots import (
    AcceptanceRecord,
    AssignmentEvent,
    DeliveryRecord,
    DraftRecord,
    ExpertRecord,
    GrantRecord,
    IncubationRecord,
    ManualReleaseRecord,
    MethodVersionRecord,
    ProposalRecord,
    QuestionRecord,
    RequestRecord,
    RequestVersionRecord,
    TestOutputRecord,
    TestRecord,
    TestSetRecord,
    WorkdraftEntryRecord,
    WorkdraftRecord,
)
from app.domain.knowbots.drafts import MANIFEST_SCHEMA, OUTPUTS_EXPIRED
from app.domain.knowbots.lifecycle import ACTIVE_TESTS
from app.domain.security import Principal
from app.infrastructure.models.knowbots import (
    FormalTestSuite,
    FormalTrialBinding,
    KnowbotAcceptance,
    KnowbotDelivery,
    KnowbotDraft,
    KnowbotExpert,
    KnowbotIncubation,
    KnowbotManualRelease,
    KnowbotMethod,
    KnowbotMethodVersion,
    KnowbotPlatformGrant,
    KnowbotQuestion,
    KnowbotRequest,
    KnowbotRequestVersion,
    KnowbotTest,
    KnowbotTestOutput,
    KnowbotTestSet,
    KnowbotWorkdraft,
    KnowbotWorkdraftProposal,
    KnowbotWorkdraftRecord,
)
from app.infrastructure.repositories.program_reviews import SqlProgramReviews
from app.infrastructure.repositories.workshop_editor import SqlToolCandidates

# 0012 起准专家只改这几栏；run、报告、交付几栏不再写（内容在测试、专家表）
DRAFT_FIELDS = frozenset(
    {"status", "rules_reviewed_by", "rules_reviewed_at", "user_review"}
)
TEST_FIELDS = frozenset(
    {
        "status",
        "finished_at",
        "report",
        "error",
        "test_set_version",
        "case_grants",
        "evidence",
    }
)
EXPERT_FIELDS = frozenset(
    {
        "returned_by",
        "returned_at",
        "user_accepted",
        "user_decided_by",
        "user_decided_at",
        "review_approved",
        "review_listing",
        "review_reason",
        "reviewed_by",
        "reviewed_at",
        "listed_at",
        "knowmart_knowbot_id",
        "digest",
        "delivery",
        "delivery_error",
        "stopped_at",
        "stopped_by",
        "stop_reason",
        "unlisted_sent_at",
    }
)


DELIVERY_FIELDS = frozenset(
    {
        "status",
        "binding_check",
        "auto_check",
        "consents",
        "rerun_test_id",
        "rerun_attempts",
        "rerun_spent",
        "decided_by",
        "decided_at",
        "reason",
        "category",
        "delivered_at",
        "delivery_error",
        "receipt",
        "consent_ended_at",
        "withdrawn_by",
        "withdrawn_at",
        "withdraw_reason",
    }
)


def _delivery(row: KnowbotDelivery) -> DeliveryRecord:
    return DeliveryRecord(
        id=row.id,
        expert_id=row.expert_id,
        request_id=row.request_id,
        listing=row.listing,
        test_mode=row.test_mode,
        needs_rerun=row.needs_rerun,
        submitted_by=row.submitted_by,
        submitted_at=row.submitted_at,
        conversion=row.conversion,
        budget_limit=row.budget_limit,
        bindings=list(row.bindings or []),
        **{name: getattr(row, name) for name in DELIVERY_FIELDS},
    )


GRANT_FIELDS = frozenset(
    {
        "status",
        "budget_limit",
        "expires_at",
        "decided_by",
        "decided_at",
        "reason",
        "ended_by",
        "ended_at",
    }
)


def _grant(row: KnowbotPlatformGrant) -> GrantRecord:
    return GrantRecord(
        id=row.id,
        request_id=row.request_id,
        kind=row.kind,
        status=row.status,
        budget_limit=row.budget_limit,
        granted_by=row.granted_by,
        granted_at=row.granted_at,
        draft_id=row.draft_id,
        expires_at=row.expires_at,
        decided_by=row.decided_by,
        decided_at=row.decided_at,
        reason=row.reason,
        ended_by=row.ended_by,
        ended_at=row.ended_at,
    )


PROPOSAL_FIELDS = frozenset({"state", "decided_at", "records"})


def _proposal(row: KnowbotWorkdraftProposal) -> ProposalRecord:
    return ProposalRecord(
        id=row.id,
        request_id=row.request_id,
        path=row.path,
        op=row.op,
        value=row.value,
        reason=row.reason,
        proposed_by=row.proposed_by,
        proposed_at=row.proposed_at,
        state=row.state,
        decided_at=row.decided_at,
        records=list(row.records or []),
    )


def _request(row: KnowbotRequest) -> RequestRecord:
    return RequestRecord(
        id=row.id,
        owner_subject=row.owner_subject,
        title=row.title,
        runtime=row.runtime,
        idea=row.idea,
        cases=row.cases,
        created_at=row.created_at,
        consent_version=row.consent_version,
        latest_version=row.latest_version,
        case_answers=row.case_answers or {},
        incubation_mode=row.incubation_mode,
        origin=row.origin,
        directory_sent=row.directory_sent,
    )


def _version(row: KnowbotRequestVersion) -> RequestVersionRecord:
    return RequestVersionRecord(
        request_id=row.request_id,
        version=row.version,
        idea=row.idea,
        cases=row.cases,
        consent_version=row.consent_version,
        created_by=row.created_by,
        created_at=row.created_at,
    )


def _acceptance(row: KnowbotAcceptance) -> AcceptanceRecord:
    return AcceptanceRecord(
        request_id=row.request_id,
        version=row.version,
        accepted=row.accepted,
        checks=row.checks,
        reason=row.reason,
        decided_by=row.decided_by,
        decided_at=row.decided_at,
        trial=row.trial,
        kind=row.kind,
    )


def _draft(row: KnowbotDraft) -> DraftRecord:
    return DraftRecord(
        id=row.id,
        request_id=row.request_id,
        revision=row.revision,
        version=row.version,
        status=row.status,
        manifest=row.manifest,
        rules_reviewed_by=row.rules_reviewed_by,
        rules_reviewed_at=row.rules_reviewed_at,
        created_at=row.created_at,
        request_version=row.request_version,
        user_review=row.user_review,
        mode=row.mode,
    )


def _workdraft(row: KnowbotWorkdraft) -> WorkdraftRecord:
    return WorkdraftRecord(
        id=row.id,
        request_id=row.request_id,
        method_id=row.method_id,
        owner_subject=row.owner_subject,
        body=row.body,
        sources=row.sources or {},
        revision=row.revision,
        created_at=row.created_at,
        updated_at=row.updated_at,
        data_formats=row.data_formats or {},
        draft_contract=row.draft_contract,
        htn_state=row.htn_state,
        parent_gap=row.parent_gap,
    )


def _entry(row: KnowbotWorkdraftRecord) -> WorkdraftEntryRecord:
    return WorkdraftEntryRecord(
        id=row.id,
        workdraft_id=row.workdraft_id,
        kind=row.kind,
        actor_subject=row.actor_subject,
        actor_role=row.actor_role,
        text=row.text,
        path=row.path,
        suggestion_ref=row.suggestion_ref,
        created_at=row.created_at,
    )


def _test(row: KnowbotTest) -> TestRecord:
    return TestRecord(
        id=row.id,
        request_id=row.request_id,
        number=row.number,
        draft_id=row.draft_id,
        status=row.status,
        run_id=row.run_id,
        started_at=row.started_at,
        budget_limit=row.budget_limit,
        timeout_seconds=row.timeout_seconds,
        started_by=row.started_by,
        finished_at=row.finished_at,
        report=row.report,
        error=row.error,
        test_set_version=row.test_set_version,
        case_grants=list(row.case_grants or []),
        mode=row.mode,
        environment_id=row.environment_id,
        workspace_root=row.workspace_root,
        evidence=row.evidence,
    )


def _manual_release(row: KnowbotManualRelease) -> ManualReleaseRecord:
    return ManualReleaseRecord(
        **{
            name: getattr(row, name)
            for name in ManualReleaseRecord.__dataclass_fields__
        }
    )


def _expert(row: KnowbotExpert) -> ExpertRecord:
    return ExpertRecord(
        id=row.id,
        request_id=row.request_id,
        version=row.version,
        draft_id=row.draft_id,
        created_at=row.created_at,
        test_id=row.test_id,
        **{name: getattr(row, name) for name in EXPERT_FIELDS},
        trial=row.trial,
        needs_return=row.needs_return,
        manual_release=row.manual_release,
    )


QUESTION_FIELDS = frozenset(
    {
        "route",
        "route_reason",
        "answer",
        "answered_by",
        "answered_at",
        "sent_at",
        "last_error",
        "data_state",
    }
)


INCUBATION_FIELDS = frozenset(
    {
        "status",
        "spent",
        "task_id",
        "waiting_for",
        "error",
        "handback",
        "review",
        "decisions",
        "started_at",
        "finished_at",
    }
)


def _incubation(row: KnowbotIncubation) -> IncubationRecord:
    return IncubationRecord(
        id=row.id,
        request_id=row.request_id,
        workdraft_id=row.workdraft_id,
        owner_subject=row.owner_subject,
        round=row.round,
        mode=row.mode,
        platform_grant_id=row.platform_grant_id,
        action=row.action,
        instruction=row.instruction,
        step_id=row.step_id,
        status=row.status,
        budget_limit=row.budget_limit,
        spent=row.spent,
        timeout_seconds=row.timeout_seconds,
        run_id=row.run_id,
        task_id=row.task_id,
        environment_id=row.environment_id,
        workspace_root=row.workspace_root,
        waiting_for=row.waiting_for,
        request_version=row.request_version,
        seed=dict(row.seed),
        workdraft_revision=row.workdraft_revision,
        answer_ids=list(row.answer_ids or []),
        error=row.error,
        handback=row.handback,
        review=row.review,
        decisions=dict(row.decisions or {}),
        started_at=row.started_at,
        finished_at=row.finished_at,
        created_at=row.created_at,
    )


def _question(row: KnowbotQuestion) -> QuestionRecord:
    return QuestionRecord(
        id=row.id,
        draft_id=row.draft_id,
        run_id=row.run_id,
        question_id=row.question_id,
        case_id=row.case_id,
        kind=row.kind,
        text=row.text,
        options=row.options,
        allow_free_text=row.allow_free_text,
        asked_at=row.asked_at,
        step_id=row.step_id,
        key=row.key,
        route=row.route,
        route_reason=row.route_reason,
        answer=row.answer,
        answered_by=row.answered_by,
        answered_at=row.answered_at,
        sent_at=row.sent_at,
        last_error=row.last_error,
        requests=list(row.requests or []),
        data_state=row.data_state,
        incubation_id=row.incubation_id,
        request_id=row.request_id,
        proposal=row.proposal,
    )


def visible_requests():
    """A fixed-only parent retires once it has no newer author work."""
    draft = select(KnowbotDraft.id).where(KnowbotDraft.request_id == KnowbotRequest.id)
    schema = KnowbotDraft.manifest["schema"].astext
    fixed_latest = draft.where(
        schema == MANIFEST_SCHEMA,
        KnowbotDraft.request_version == KnowbotRequest.latest_version,
    ).exists()
    other_draft = draft.where(schema.is_distinct_from(MANIFEST_SCHEMA)).exists()
    current_work = (
        select(KnowbotWorkdraft.id)
        .where(
            KnowbotWorkdraft.request_id == KnowbotRequest.id,
            func.jsonb_typeof(KnowbotWorkdraft.draft_contract) == "object",
        )
        .exists()
    )
    return select(KnowbotRequest).where(or_(~fixed_latest, other_draft, current_work))


def _assignment(row: Any) -> AssignmentEvent:
    return AssignmentEvent(**{k: row[k] for k in AssignmentEvent.__dataclass_fields__})


class SqlKnowlabRepository(SqlToolCandidates, SqlProgramReviews):
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self._depth = 0

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        outer = self._depth == 0
        self._depth += 1
        try:
            yield
            if outer:
                await self.session.commit()
        except BaseException:
            if outer:
                await self.session.rollback()
            raise
        finally:
            self._depth -= 1

    async def author_binding(
        self, handler: Principal, owner: str, *, lock: bool
    ) -> tuple[str, int] | None:
        # Do not infer the original author's issuer or organization from the
        # current login. The local, verified web binding must still be active.
        query = """
            SELECT u.organization, u.session_epoch
              FROM auth_user u JOIN auth_user s ON u.issuer=s.issuer
             WHERE s.id=:staff AND s.subject=:subject AND s.issuer=:issuer
               AND s.active AND s.surface='admin' AND s.organization='sunmoon-staff'
               AND s.session_epoch=:epoch
               AND u.subject=:owner AND u.active AND u.surface='web'
               AND u.organization <> s.organization AND u.subject <> s.subject
        """
        if lock:
            query += " FOR SHARE OF u, s"
        row = (
            await self.session.execute(
                text(query),
                dict(
                    staff=handler.actor_id,
                    subject=handler.subject,
                    issuer=handler.issuer,
                    epoch=handler.session_epoch,
                    owner=owner,
                ),
            )
        ).one_or_none()
        return (row.organization, row.session_epoch) if row else None

    async def staff_requests(
        self, now: datetime, job: str, actor_id: uuid.UUID | None
    ) -> Sequence[RequestRecord]:
        # Do not assemble personal applications for the staff desk. This first
        # pass narrows candidates only. Live grants and item revisions are
        # checked again before projecting any content or returning counts.
        grant = KnowbotPlatformGrant
        expert = KnowbotExpert
        delivery = KnowbotDelivery
        delegated = select(grant.id).where(
            grant.request_id == KnowbotRequest.id,
            grant.granted_by == KnowbotRequest.owner_subject,
            grant.status.in_(("active", "pending")),
            grant.ended_at.is_(None),
            or_(grant.expires_at.is_(None), grant.expires_at > now),
        )
        if job in ("knowlab.testing", "knowlab.delivery"):
            delegated = delegated.where(grant.kind == "test", grant.status == "active")
        eligible = delegated.exists()
        if job in ("knowlab.delivery", "knowlab.manager"):
            eligible = or_(
                eligible,
                select(expert.id)
                .where(
                    expert.request_id == KnowbotRequest.id,
                    expert.needs_return.is_(True),
                    expert.returned_at.is_(None),
                )
                .exists(),
                select(delivery.id)
                .where(
                    delivery.request_id == KnowbotRequest.id,
                    delivery.status.in_(("reviewing", "approved")),
                    delivery.delivered_at.is_(None),
                )
                .exists(),
            )
        query = visible_requests().where(eligible)
        if actor_id is not None:
            query = query.where(
                KnowbotRequest.id.in_(
                    text("""
                SELECT a.request_id FROM knowbot_assignment_event a
                WHERE a.actor_id=:operator AND a.job=:job
                  AND a.action='claim' AND a.expires_at>:at
                  AND NOT EXISTS (
                    SELECT FROM knowbot_assignment_event b
                    WHERE b.item_id=a.item_id AND b.revision>a.revision
                  )
            """).bindparams(operator=actor_id, job=job, at=now)
                )
            )
        rows = await self.session.scalars(
            query.execution_options(populate_existing=True)
        )
        return [_request(row) for row in rows]

    async def latest_assignments(
        self, request_ids: Collection[uuid.UUID]
    ) -> Sequence[AssignmentEvent]:
        if not request_ids:
            return []
        rows = await self.session.execute(
            text("""
                SELECT DISTINCT ON (item_id) * FROM knowbot_assignment_event
                WHERE request_id = ANY(CAST(:ids AS uuid[]))
                ORDER BY item_id, revision DESC
            """),
            {"ids": list(request_ids)},
        )
        return [_assignment(row) for row in rows.mappings()]

    async def assignment_receipt(
        self, operation_id: uuid.UUID
    ) -> AssignmentEvent | None:
        result = await self.session.execute(
            text("SELECT * FROM knowbot_assignment_event WHERE operation_id=:op"),
            {"op": operation_id},
        )
        row = result.mappings().one_or_none()
        return _assignment(row) if row is not None else None

    async def record_assignment(self, event: AssignmentEvent) -> None:
        # Only server-defined dataclass fields become column names.
        values = asdict(event)
        columns = ", ".join(values)
        params = ", ".join(f":{key}" for key in values)
        saved = await self.session.execute(
            text(
                f"INSERT INTO knowbot_assignment_event ({columns}) VALUES ({params}) "
                "ON CONFLICT DO NOTHING RETURNING revision"
            ),
            values,
        )
        if saved.scalar_one_or_none() is None:
            raise ConcurrencyConflictError(
                "Assignment changed", code="assignment_changed"
            )

    async def create_request(
        self,
        *,
        owner_subject: str,
        title: str,
        runtime: str,
        idea: dict[str, Any],
        cases: list[dict[str, Any]],
        consent_version: int = 1,
        origin: dict[str, Any] | None = None,
    ) -> RequestRecord:
        row = KnowbotRequest(
            id=uuid.uuid4(),
            owner_subject=owner_subject,
            title=title,
            runtime=runtime,
            idea=idea,
            cases=cases,
            consent_version=consent_version,
            latest_version=1,
            case_answers={},
            origin=origin,
        )
        self.session.add(row)
        await self.session.flush()
        self.session.add(
            KnowbotRequestVersion(
                request_id=row.id,
                version=1,
                idea=idea,
                cases=cases,
                consent_version=consent_version,
                created_by=owner_subject,
            )
        )
        await self.session.flush()
        await self.session.refresh(row)
        return _request(row)

    # ---------- 创意版本与受理单 ----------
    async def add_version(
        self,
        *,
        request_id: uuid.UUID,
        version: int,
        idea: dict[str, Any],
        cases: list[dict[str, Any]],
        consent_version: int,
        created_by: str,
    ) -> RequestVersionRecord:
        row = KnowbotRequestVersion(
            request_id=request_id,
            version=version,
            idea=idea,
            cases=cases,
            consent_version=consent_version,
            created_by=created_by,
        )
        self.session.add(row)
        await self.session.flush()
        await self.session.execute(
            update(KnowbotRequest)
            .where(KnowbotRequest.id == request_id)
            .values(
                latest_version=version,
                idea=idea,
                cases=cases,
                consent_version=consent_version,
            )
        )
        await self.session.refresh(row)
        return _version(row)

    async def get_version(
        self, request_id: uuid.UUID, version: int
    ) -> RequestVersionRecord | None:
        row = await self.session.get(KnowbotRequestVersion, (request_id, version))
        return None if row is None else _version(row)

    async def list_versions(
        self, request_ids: Collection[uuid.UUID] | None = None
    ) -> Sequence[RequestVersionRecord]:
        query = select(KnowbotRequestVersion).order_by(
            KnowbotRequestVersion.request_id, KnowbotRequestVersion.version
        )
        if request_ids is not None:
            query = query.where(KnowbotRequestVersion.request_id.in_(request_ids))
        return [_version(r) for r in (await self.session.execute(query)).scalars()]

    async def add_acceptance(self, record: AcceptanceRecord) -> None:
        self.session.add(
            KnowbotAcceptance(
                request_id=record.request_id,
                version=record.version,
                accepted=record.accepted,
                checks=record.checks,
                reason=record.reason,
                decided_by=record.decided_by,
                decided_at=record.decided_at,
                trial=record.trial,
                kind=record.kind,
            )
        )
        try:
            async with self.session.begin_nested():
                await self.session.flush()
        except IntegrityError as exc:
            raise ConcurrencyConflictError(
                "This version already has its acceptance", code="already_decided"
            ) from exc

    async def get_acceptance(
        self, request_id: uuid.UUID, version: int
    ) -> AcceptanceRecord | None:
        row = await self.session.get(KnowbotAcceptance, (request_id, version))
        return None if row is None else _acceptance(row)

    async def list_acceptances(
        self, request_ids: Collection[uuid.UUID] | None = None
    ) -> Sequence[AcceptanceRecord]:
        query = select(KnowbotAcceptance).order_by(
            KnowbotAcceptance.request_id, KnowbotAcceptance.version
        )
        if request_ids is not None:
            query = query.where(KnowbotAcceptance.request_id.in_(request_ids))
        return [_acceptance(r) for r in (await self.session.execute(query)).scalars()]

    async def get_request(self, request_id: uuid.UUID) -> RequestRecord | None:
        # 改版、记答案走 update，身份表里那份可能旧了：每次都读库
        row = (
            await self.session.execute(
                visible_requests()
                .where(KnowbotRequest.id == request_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        return None if row is None else _request(row)

    async def request_by_origin(
        self, owner_subject: str, key: str
    ) -> RequestRecord | None:
        row = await self.session.scalar(
            select(KnowbotRequest).where(
                KnowbotRequest.owner_subject == owner_subject,
                KnowbotRequest.origin["key"].astext == key,
            )
        )
        return _request(row) if row is not None else None

    async def list_requests_for_owner(
        self, owner_subject: str
    ) -> Sequence[RequestRecord]:
        rows = (
            await self.session.execute(
                visible_requests()
                .where(KnowbotRequest.owner_subject == owner_subject)
                .order_by(KnowbotRequest.created_at.desc(), KnowbotRequest.id)
                .execution_options(populate_existing=True)
            )
        ).scalars()
        return [_request(r) for r in rows]

    async def list_requests(self) -> Sequence[RequestRecord]:
        rows = (
            await self.session.execute(
                visible_requests()
                .order_by(KnowbotRequest.created_at.desc(), KnowbotRequest.id)
                .execution_options(populate_existing=True)
            )
        ).scalars()
        return [_request(r) for r in rows]

    async def set_incubation_mode(self, request_id: uuid.UUID, mode: str) -> None:
        await self.session.execute(
            update(KnowbotRequest)
            .where(KnowbotRequest.id == request_id)
            .values(incubation_mode=mode)
        )

    async def replace_acceptance(self, record: AcceptanceRecord) -> None:
        await self.session.execute(
            update(KnowbotAcceptance)
            .where(
                KnowbotAcceptance.request_id == record.request_id,
                KnowbotAcceptance.version == record.version,
            )
            .values(
                accepted=record.accepted,
                checks=record.checks,
                reason=record.reason,
                decided_by=record.decided_by,
                decided_at=record.decided_at,
                trial=record.trial,
                kind=record.kind,
            )
        )

    # ---------- 给平台的授权 ----------
    async def add_grant(self, record: GrantRecord) -> None:
        self.session.add(
            KnowbotPlatformGrant(
                id=record.id,
                request_id=record.request_id,
                kind=record.kind,
                draft_id=record.draft_id,
                status=record.status,
                budget_limit=record.budget_limit,
                granted_by=record.granted_by,
                granted_at=record.granted_at,
                expires_at=record.expires_at,
            )
        )
        try:
            async with self.session.begin_nested():
                await self.session.flush()
        except IntegrityError as exc:
            raise ConcurrencyConflictError(
                "There is already a live grant", code="grant_exists"
            ) from exc

    async def get_grant(
        self, grant_id: uuid.UUID, *, for_update: bool = False
    ) -> GrantRecord | None:
        query = select(KnowbotPlatformGrant).where(KnowbotPlatformGrant.id == grant_id)
        if for_update:
            query = query.with_for_update()
        row = (
            await self.session.execute(query.execution_options(populate_existing=True))
        ).scalar_one_or_none()
        return None if row is None else _grant(row)

    async def list_grants(
        self, request_ids: Collection[uuid.UUID] | None = None
    ) -> Sequence[GrantRecord]:
        query = select(KnowbotPlatformGrant).order_by(
            KnowbotPlatformGrant.granted_at, KnowbotPlatformGrant.id
        )
        if request_ids is not None:
            query = query.where(KnowbotPlatformGrant.request_id.in_(request_ids))
        return [
            _grant(r)
            for r in (
                await self.session.execute(
                    query.execution_options(populate_existing=True)
                )
            ).scalars()
        ]

    async def update_grant(self, grant_id: uuid.UUID, **changes: Any) -> None:
        unknown = set(changes) - GRANT_FIELDS
        if unknown:
            raise ValueError(f"unknown grant fields: {sorted(unknown)}")
        await self.session.execute(
            update(KnowbotPlatformGrant)
            .where(KnowbotPlatformGrant.id == grant_id)
            .values(**changes)
        )

    # ---------- 运营的提议 ----------
    async def add_proposals(self, records: Sequence[ProposalRecord]) -> None:
        for r in records:
            self.session.add(
                KnowbotWorkdraftProposal(
                    id=r.id,
                    request_id=r.request_id,
                    path=r.path,
                    op=r.op,
                    value=r.value,
                    reason=r.reason,
                    proposed_by=r.proposed_by,
                    proposed_at=r.proposed_at,
                    state=r.state,
                    records=list(r.records),
                )
            )
        await self.session.flush()

    async def get_proposal(
        self, proposal_id: uuid.UUID, *, for_update: bool = False
    ) -> ProposalRecord | None:
        query = select(KnowbotWorkdraftProposal).where(
            KnowbotWorkdraftProposal.id == proposal_id
        )
        if for_update:
            query = query.with_for_update()
        row = (await self.session.execute(query)).scalar_one_or_none()
        return None if row is None else _proposal(row)

    async def list_proposals(self, request_id: uuid.UUID) -> Sequence[ProposalRecord]:
        query = (
            select(KnowbotWorkdraftProposal)
            .where(KnowbotWorkdraftProposal.request_id == request_id)
            .order_by(KnowbotWorkdraftProposal.proposed_at, KnowbotWorkdraftProposal.id)
        )
        return [
            _proposal(r)
            for r in (
                await self.session.execute(
                    query.execution_options(populate_existing=True)
                )
            ).scalars()
        ]

    async def update_proposal(self, proposal_id: uuid.UUID, **changes: Any) -> None:
        unknown = set(changes) - PROPOSAL_FIELDS
        if unknown:
            raise ValueError(f"unknown proposal fields: {sorted(unknown)}")
        await self.session.execute(
            update(KnowbotWorkdraftProposal)
            .where(KnowbotWorkdraftProposal.id == proposal_id)
            .values(**changes)
        )

    async def lock_request(self, request_id: uuid.UUID) -> None:
        await self.session.execute(
            select(KnowbotRequest.id)
            .where(KnowbotRequest.id == request_id)
            .with_for_update()
        )

    async def create_draft(
        self,
        *,
        draft_id: uuid.UUID | None = None,
        request_id: uuid.UUID,
        request_version: int,
        revision: int,
        version: str,
        manifest: dict[str, Any],
        mode: str = "platform",
    ) -> DraftRecord:
        row = KnowbotDraft(
            id=draft_id or uuid.uuid4(),
            request_id=request_id,
            request_version=request_version,
            revision=revision,
            version=version,
            status="pending_test",
            manifest=manifest,
            run_attempts=0,
            mode=mode,
        )
        self.session.add(row)
        await self.session.flush()
        await self.session.refresh(row)
        return _draft(row)

    async def get_draft(
        self, draft_id: uuid.UUID, *, for_update: bool = False
    ) -> DraftRecord | None:
        query = select(KnowbotDraft).where(KnowbotDraft.id == draft_id)
        if for_update:
            query = query.with_for_update()
        row = (
            await self.session.execute(query.execution_options(populate_existing=True))
        ).scalar_one_or_none()
        return None if row is None else _draft(row)

    async def list_drafts(
        self,
        *,
        status: str | None = None,
        request_id: uuid.UUID | None = None,
        request_ids: Collection[uuid.UUID] | None = None,
    ) -> Sequence[DraftRecord]:
        query = select(KnowbotDraft).order_by(
            KnowbotDraft.created_at, KnowbotDraft.revision
        )
        if status is not None:
            query = query.where(KnowbotDraft.status == status)
        if request_id is not None:
            query = query.where(KnowbotDraft.request_id == request_id)
        if request_ids is not None:
            query = query.where(KnowbotDraft.request_id.in_(request_ids))
        rows = (
            await self.session.execute(query.execution_options(populate_existing=True))
        ).scalars()
        return [_draft(r) for r in rows]

    async def update_draft(self, draft_id: uuid.UUID, **changes: Any) -> None:
        unknown = set(changes) - DRAFT_FIELDS
        if unknown:
            raise ValueError(f"unknown draft fields: {sorted(unknown)}")
        await self.session.execute(
            update(KnowbotDraft).where(KnowbotDraft.id == draft_id).values(**changes)
        )

    # ---------- 测试 ----------
    async def create_test(self, record: TestRecord) -> TestRecord:
        row = KnowbotTest(
            id=record.id,
            request_id=record.request_id,
            number=record.number,
            draft_id=record.draft_id,
            status=record.status,
            budget_limit=record.budget_limit,
            timeout_seconds=record.timeout_seconds,
            run_id=record.run_id,
            started_by=record.started_by,
            started_at=record.started_at,
            test_set_version=record.test_set_version,
            case_grants=list(record.case_grants),
            mode=record.mode,
            environment_id=record.environment_id,
            workspace_root=record.workspace_root,
        )
        self.session.add(row)
        try:
            async with self.session.begin_nested():
                await self.session.flush()
        except IntegrityError as exc:
            raise ConcurrencyConflictError(
                "Another test of this knowbot is running", code="test_running"
            ) from exc
        await self.session.refresh(row)
        return _test(row)

    async def get_test(
        self, test_id: uuid.UUID, *, for_update: bool = False
    ) -> TestRecord | None:
        query = select(KnowbotTest).where(KnowbotTest.id == test_id)
        if for_update:
            query = query.with_for_update()
        row = (
            await self.session.execute(query.execution_options(populate_existing=True))
        ).scalar_one_or_none()
        return None if row is None else _test(row)

    async def next_tests_to_refresh(
        self, statuses: Collection[str], limit: int, at: datetime
    ) -> Sequence[TestRecord]:
        query = (
            select(KnowbotTest)
            .where(KnowbotTest.status.in_(statuses))
            .order_by(KnowbotTest.last_polled_at.asc().nulls_first(), KnowbotTest.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        rows = (await self.session.scalars(query)).all()
        for row in rows:
            row.last_polled_at = at
        return [_test(row) for row in rows]

    async def list_tests(
        self,
        *,
        request_ids: Collection[uuid.UUID] | None = None,
        draft_id: uuid.UUID | None = None,
        statuses: Collection[str] | None = None,
    ) -> Sequence[TestRecord]:
        query = select(KnowbotTest).order_by(KnowbotTest.request_id, KnowbotTest.number)
        if request_ids is not None:
            query = query.where(KnowbotTest.request_id.in_(request_ids))
        if draft_id is not None:
            query = query.where(KnowbotTest.draft_id == draft_id)
        if statuses is not None:
            query = query.where(KnowbotTest.status.in_(list(statuses)))
        rows = (
            await self.session.execute(query.execution_options(populate_existing=True))
        ).scalars()
        return [_test(r) for r in rows]

    async def last_self_test(self, owner_subject: str) -> TestRecord | None:
        row = (
            await self.session.execute(
                select(KnowbotTest)
                .join(KnowbotRequest, KnowbotRequest.id == KnowbotTest.request_id)
                .where(
                    KnowbotRequest.owner_subject == owner_subject,
                    KnowbotTest.mode == "self",
                    KnowbotTest.environment_id.is_not(None),
                    KnowbotTest.workspace_root.is_not(None),
                )
                .order_by(KnowbotTest.started_at.desc())
                .limit(1)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        return None if row is None else _test(row)

    async def update_test(self, test_id: uuid.UUID, **changes: Any) -> None:
        unknown = set(changes) - TEST_FIELDS
        if unknown:
            raise ValueError(f"unknown test fields: {sorted(unknown)}")
        await self.session.execute(
            update(KnowbotTest).where(KnowbotTest.id == test_id).values(**changes)
        )

    async def find_test_by_run(self, run_id: str) -> TestRecord | None:
        row = (
            await self.session.execute(
                select(KnowbotTest)
                .where(KnowbotTest.run_id == run_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        return None if row is None else _test(row)

    # ---------- 专家 ----------
    async def create_manual_release(
        self, record: ManualReleaseRecord
    ) -> ManualReleaseRecord:
        from dataclasses import asdict

        row = KnowbotManualRelease(**asdict(record))
        self.session.add(row)
        await self.session.flush()
        return record

    async def get_manual_release(
        self, release_id: uuid.UUID, *, for_update: bool = False
    ) -> ManualReleaseRecord | None:
        query = select(KnowbotManualRelease).where(
            KnowbotManualRelease.id == release_id
        )
        if for_update:
            query = query.with_for_update().execution_options(populate_existing=True)
        row = (await self.session.execute(query)).scalar_one_or_none()
        return None if row is None else _manual_release(row)

    async def list_manual_releases(
        self, *, owner_subject: str | None = None
    ) -> Sequence[ManualReleaseRecord]:
        query = select(KnowbotManualRelease).order_by(
            KnowbotManualRelease.requested_at.desc()
        )
        if owner_subject is not None:
            query = query.where(KnowbotManualRelease.owner_subject == owner_subject)
        return [
            _manual_release(row)
            for row in (await self.session.execute(query)).scalars()
        ]

    async def decide_manual_release(
        self,
        release_id: uuid.UUID,
        *,
        status: str,
        actor: str,
        at: datetime,
        reason: str,
        expert_id: uuid.UUID | None,
    ) -> None:
        result = await self.session.execute(
            update(KnowbotManualRelease)
            .where(
                KnowbotManualRelease.id == release_id,
                KnowbotManualRelease.status == "pending",
            )
            .values(
                status=status,
                decided_by=actor,
                decided_at=at,
                decision_reason=reason,
                expert_id=expert_id,
            )
        )
        if cast(CursorResult, result).rowcount != 1:
            raise ConcurrencyConflictError(
                "Manual release already decided", code="manual_release_decided"
            )

    async def create_expert(self, record: ExpertRecord) -> ExpertRecord:
        row = KnowbotExpert(
            id=record.id,
            request_id=record.request_id,
            version=record.version,
            draft_id=record.draft_id,
            test_id=record.test_id,
            created_at=record.created_at,
            trial=record.trial,
            needs_return=record.needs_return,
            manual_release=record.manual_release,
        )
        self.session.add(row)
        try:
            async with self.session.begin_nested():
                await self.session.flush()
        except IntegrityError as exc:
            raise ConcurrencyConflictError(
                "This expert version already exists", code="expert_version_taken"
            ) from exc
        await self.session.refresh(row)
        return _expert(row)

    async def get_expert(
        self, expert_id: uuid.UUID, *, for_update: bool = False
    ) -> ExpertRecord | None:
        query = select(KnowbotExpert).where(KnowbotExpert.id == expert_id)
        if for_update:
            query = query.with_for_update()
        row = (
            await self.session.execute(query.execution_options(populate_existing=True))
        ).scalar_one_or_none()
        return None if row is None else _expert(row)

    async def list_experts(
        self, request_ids: Collection[uuid.UUID] | None = None
    ) -> Sequence[ExpertRecord]:
        query = select(KnowbotExpert).order_by(
            KnowbotExpert.request_id, KnowbotExpert.version
        )
        if request_ids is not None:
            query = query.where(KnowbotExpert.request_id.in_(request_ids))
        rows = (
            await self.session.execute(query.execution_options(populate_existing=True))
        ).scalars()
        return [_expert(r) for r in rows]

    async def experts_unlisted_unsent(self, limit: int = 100) -> Sequence[ExpertRecord]:
        rows = (
            await self.session.execute(
                select(KnowbotExpert)
                .where(
                    KnowbotExpert.unlisted_sent_at.is_(None),
                    KnowbotExpert.listed_at.is_(None),
                    or_(
                        KnowbotExpert.user_accepted.is_(False),
                        KnowbotExpert.review_approved.is_(False),
                    ),
                )
                .order_by(KnowbotExpert.created_at, KnowbotExpert.id)
                .limit(limit)
            )
        ).scalars()
        return [_expert(r) for r in rows]

    async def update_expert(self, expert_id: uuid.UUID, **changes: Any) -> None:
        unknown = set(changes) - EXPERT_FIELDS
        if unknown:
            raise ValueError(f"unknown expert fields: {sorted(unknown)}")
        await self.session.execute(
            update(KnowbotExpert).where(KnowbotExpert.id == expert_id).values(**changes)
        )

    # ---------- 交付过程 ----------
    async def create_delivery(self, record: DeliveryRecord) -> DeliveryRecord:
        row = KnowbotDelivery(
            id=record.id,
            expert_id=record.expert_id,
            request_id=record.request_id,
            listing=record.listing,
            conversion=record.conversion,
            test_mode=record.test_mode,
            needs_rerun=record.needs_rerun,
            budget_limit=record.budget_limit,
            submitted_by=record.submitted_by,
            submitted_at=record.submitted_at,
            bindings=list(record.bindings),
            **{name: getattr(record, name) for name in DELIVERY_FIELDS},
        )
        self.session.add(row)
        try:
            async with self.session.begin_nested():
                await self.session.flush()
        except IntegrityError as exc:
            raise ConcurrencyConflictError(
                "This expert is already being reviewed", code="delivery_open"
            ) from exc
        await self.session.refresh(row)
        return _delivery(row)

    async def get_delivery(
        self, delivery_id: uuid.UUID, *, for_update: bool = False
    ) -> DeliveryRecord | None:
        query = select(KnowbotDelivery).where(KnowbotDelivery.id == delivery_id)
        if for_update:
            query = query.with_for_update()
        row = (
            await self.session.execute(query.execution_options(populate_existing=True))
        ).scalar_one_or_none()
        return None if row is None else _delivery(row)

    async def list_deliveries(
        self,
        request_ids: Collection[uuid.UUID] | None = None,
        *,
        expert_id: uuid.UUID | None = None,
        status: str | None = None,
    ) -> Sequence[DeliveryRecord]:
        query = select(KnowbotDelivery).order_by(
            KnowbotDelivery.submitted_at, KnowbotDelivery.id
        )
        if status is not None:
            query = query.where(KnowbotDelivery.status == status)
        if request_ids is not None:
            query = query.where(KnowbotDelivery.request_id.in_(request_ids))
        if expert_id is not None:
            query = query.where(KnowbotDelivery.expert_id == expert_id)
        rows = (
            await self.session.execute(query.execution_options(populate_existing=True))
        ).scalars()
        return [_delivery(r) for r in rows]

    async def update_delivery(self, delivery_id: uuid.UUID, **changes: Any) -> None:
        unknown = set(changes) - DELIVERY_FIELDS
        if unknown:
            raise ValueError(f"unknown delivery fields: {sorted(unknown)}")
        await self.session.execute(
            update(KnowbotDelivery)
            .where(KnowbotDelivery.id == delivery_id)
            .values(**changes)
        )

    async def deliveries_to_close(self, limit: int = 100) -> Sequence[DeliveryRecord]:
        rows = (
            await self.session.execute(
                select(KnowbotDelivery)
                .where(
                    KnowbotDelivery.status != "reviewing",
                    KnowbotDelivery.consent_ended_at.is_(None),
                )
                .order_by(KnowbotDelivery.decided_at, KnowbotDelivery.id)
                .limit(limit)
            )
        ).scalars()
        return [_delivery(r) for r in rows]

    async def get_test_set(
        self,
        request_id: uuid.UUID,
        *,
        version: int | None = None,
        from_test_id: uuid.UUID | None = None,
    ) -> TestSetRecord | None:
        query = select(KnowbotTestSet).where(KnowbotTestSet.request_id == request_id)
        if version is not None:
            query = query.where(KnowbotTestSet.version == version)
        if from_test_id is not None:
            query = query.where(KnowbotTestSet.from_test_id == from_test_id)
        row = (
            await self.session.execute(
                query.order_by(KnowbotTestSet.version.desc()).limit(1)
            )
        ).scalar_one_or_none()
        if row is None:
            return None
        return TestSetRecord(
            id=row.id,
            request_id=row.request_id,
            version=row.version,
            cases=dict(row.cases),
            created_at=row.created_at,
            from_test_id=row.from_test_id,
        )

    async def directory_rows(self) -> Sequence[dict[str, Any]]:
        """名录要的几样：每个有准专家的名称（编号、作者、名称、推过的那份）与最新那位准专家
        的版本号、修订号。只取这几栏，不读创意、清单的大栏位。"""
        latest = (
            select(
                KnowbotDraft.request_id,
                KnowbotDraft.version,
                KnowbotDraft.revision,
            )
            .where(
                KnowbotDraft.manifest["schema"].astext.is_distinct_from(MANIFEST_SCHEMA)
            )
            .distinct(KnowbotDraft.request_id)
            .order_by(KnowbotDraft.request_id, KnowbotDraft.revision.desc())
            .subquery()
        )
        rows = (
            await self.session.execute(
                select(
                    KnowbotRequest.id,
                    KnowbotRequest.owner_subject,
                    KnowbotRequest.title,
                    KnowbotRequest.directory_sent,
                    latest.c.version,
                    latest.c.revision,
                )
                .join(latest, latest.c.request_id == KnowbotRequest.id)
                .order_by(KnowbotRequest.created_at, KnowbotRequest.id)
            )
        ).all()
        return [
            {
                "request_id": r[0],
                "owner_subject": r[1],
                "title": r[2],
                "directory_sent": r[3],
                "version": r[4],
                "revision": r[5],
            }
            for r in rows
        ]

    async def set_directory_sent(
        self, request_id: uuid.UUID, sent: dict[str, Any]
    ) -> None:
        await self.session.execute(
            update(KnowbotRequest)
            .where(KnowbotRequest.id == request_id)
            .values(directory_sent=sent)
        )

    async def tests_without_evidence(
        self, now: datetime, limit: int = 100
    ) -> Sequence[TestRecord]:
        rows = (
            await self.session.execute(
                select(KnowbotTest)
                .where(
                    KnowbotTest.status.in_(("passed", "failed")),
                    or_(
                        KnowbotTest.evidence.is_(None),
                        KnowbotTest.evidence["retry_after"].astext <= now.isoformat(),
                    ),
                )
                .order_by(KnowbotTest.finished_at, KnowbotTest.id)
                .limit(limit)
            )
        ).scalars()
        return [_test(r) for r in rows]

    async def set_consent_version(self, request_id: uuid.UUID, version: int) -> None:
        await self.session.execute(
            update(KnowbotRequest)
            .where(KnowbotRequest.id == request_id)
            .values(consent_version=version)
        )

    async def test_output_cases(self, draft_id: uuid.UUID, run_id: str) -> set[str]:
        rows = await self.session.execute(
            select(KnowbotTestOutput.case_id).where(
                KnowbotTestOutput.draft_id == draft_id,
                KnowbotTestOutput.run_id == run_id,
            )
        )
        return set(rows.scalars())

    async def expire_test_outputs(self, before: datetime) -> int:
        sql = text(
            """update knowbot_test_output o
               set outputs = null, note = :note, updated_at = now()
               from knowbot_draft d
               where o.draft_id = d.id and o.outputs is not null and (
                 exists (
                   select 1 from knowbot_expert e
                   where e.draft_id = d.id and e.listed_at < :before)
                 or exists (
                   select 1 from knowbot_draft n
                   where n.request_id = d.request_id
                     and n.created_at > d.created_at and n.created_at < :before))"""
        )
        params = {"note": OUTPUTS_EXPIRED, "before": before}
        found = cast(CursorResult[Any], await self.session.execute(sql, params))
        return found.rowcount or 0

    async def put_test_output(self, record: TestOutputRecord) -> None:
        from sqlalchemy.dialects.postgresql import insert

        await self.session.execute(
            insert(KnowbotTestOutput)
            .values(
                draft_id=record.draft_id,
                run_id=record.run_id,
                case_id=record.case_id,
                outputs=record.outputs,
                note=record.note,
            )
            .on_conflict_do_nothing()
        )

    async def list_test_outputs(
        self, draft_id: uuid.UUID, run_id: str
    ) -> Sequence[TestOutputRecord]:
        rows = (
            await self.session.execute(
                select(KnowbotTestOutput)
                .where(
                    KnowbotTestOutput.draft_id == draft_id,
                    KnowbotTestOutput.run_id == run_id,
                )
                .order_by(KnowbotTestOutput.case_id)
            )
        ).scalars()
        return [
            TestOutputRecord(
                draft_id=r.draft_id,
                run_id=r.run_id,
                case_id=r.case_id,
                outputs=r.outputs,
                note=r.note,
                fetched_at=r.created_at,
            )
            for r in rows
        ]

    async def set_case_answers(
        self, request_id: uuid.UUID, answers: dict[str, Any]
    ) -> None:
        await self.session.execute(
            update(KnowbotRequest)
            .where(KnowbotRequest.id == request_id)
            .values(case_answers=answers)
        )

    # ---------- 在售专家与工坊反馈 ----------

    async def method_feedback(self, method_id: uuid.UUID) -> list[str]:
        origin = KnowbotRequest.origin
        return list(
            await self.session.scalars(
                select(origin["gap"].astext)
                .where(
                    origin["handoff_contract"].astext == "knowlab/formal-handoff/v2",
                    origin["method_reference"]["method_id"].astext == str(method_id),
                    origin["handoff"].astext.in_(("user_demand", "author_revision")),
                )
                .order_by(KnowbotRequest.created_at, KnowbotRequest.id)
            )
        )

    # ---------- 测试中的问题 ----------
    async def add_questions(
        self, draft_id: uuid.UUID, run_id: str, questions: list[dict[str, Any]]
    ) -> None:
        from sqlalchemy.dialects.postgresql import insert

        for q in questions:
            await self.session.execute(
                insert(KnowbotQuestion)
                .values(
                    id=uuid.uuid4(),
                    draft_id=draft_id,
                    run_id=run_id,
                    question_id=q["question_id"],
                    case_id=q["case_id"],
                    step_id=q.get("step_id"),
                    kind=q["kind"],
                    key=q.get("key"),
                    text=q["text"],
                    options=list(q.get("options") or []),
                    allow_free_text=bool(q.get("allow_free_text", True)),
                    asked_at=q["asked_at"],
                    route=q.get("route"),
                    requests=list(q.get("requests") or []),
                )
                .on_conflict_do_nothing(constraint="uq_knowbot_question_once")
            )

    async def get_question(
        self, question: uuid.UUID, *, for_update: bool = False
    ) -> QuestionRecord | None:
        query = select(KnowbotQuestion).where(KnowbotQuestion.id == question)
        if for_update:
            query = query.with_for_update()
        row = (
            await self.session.execute(query.execution_options(populate_existing=True))
        ).scalar_one_or_none()
        return None if row is None else _question(row)

    async def list_questions(
        self,
        *,
        draft_id: uuid.UUID | None = None,
        open_only: bool = False,
        owner_subject: str | None = None,
        include_unsent: bool = False,
    ) -> Sequence[QuestionRecord]:
        # 测试中的问题；孵化的缺口另列（list_gaps）
        query = (
            select(KnowbotQuestion)
            .where(KnowbotQuestion.kind != "gap")
            .order_by(KnowbotQuestion.created_at, KnowbotQuestion.question_id)
        )
        if owner_subject is not None:
            query = (
                query.join(
                    KnowbotTest,
                    (KnowbotTest.run_id == KnowbotQuestion.run_id)
                    & (KnowbotTest.draft_id == KnowbotQuestion.draft_id),
                )
                .join(KnowbotRequest, KnowbotRequest.id == KnowbotTest.request_id)
                .where(
                    KnowbotRequest.owner_subject == owner_subject,
                    KnowbotTest.status.in_(ACTIVE_TESTS),
                )
            )
        if draft_id is not None:
            query = query.where(KnowbotQuestion.draft_id == draft_id)
        if open_only:
            query = query.where(
                KnowbotQuestion.sent_at.is_(None)
                if include_unsent
                else KnowbotQuestion.answer.is_(None)
            )
        rows = (
            await self.session.execute(query.execution_options(populate_existing=True))
        ).scalars()
        return [_question(r) for r in rows]

    async def latest_test_set(self, request_id: uuid.UUID) -> TestSetRecord | None:
        row = (
            await self.session.execute(
                select(KnowbotTestSet)
                .where(KnowbotTestSet.request_id == request_id)
                .order_by(KnowbotTestSet.version.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if row is None:
            return None
        return TestSetRecord(
            id=row.id,
            request_id=row.request_id,
            version=row.version,
            cases=dict(row.cases),
            created_at=row.created_at,
            from_test_id=row.from_test_id,
        )

    # ---------- AI 孵化的一轮 ----------
    async def create_incubation(self, record: IncubationRecord) -> IncubationRecord:
        row = KnowbotIncubation(
            id=record.id,
            request_id=record.request_id,
            workdraft_id=record.workdraft_id,
            owner_subject=record.owner_subject,
            round=record.round,
            mode=record.mode,
            platform_grant_id=record.platform_grant_id,
            action=record.action,
            instruction=record.instruction,
            step_id=record.step_id,
            status=record.status,
            budget_limit=record.budget_limit,
            timeout_seconds=record.timeout_seconds,
            run_id=record.run_id,
            environment_id=record.environment_id,
            workspace_root=record.workspace_root,
            request_version=record.request_version,
            seed=record.seed,
            workdraft_revision=record.workdraft_revision,
            answer_ids=list(record.answer_ids),
            decisions={},
            started_at=record.started_at,
        )
        self.session.add(row)
        try:
            async with self.session.begin_nested():
                await self.session.flush()
        except IntegrityError as exc:
            raise ConcurrencyConflictError(
                "Another round of this workdraft is running",
                code="incubation_running",
            ) from exc
        await self.session.refresh(row)
        return _incubation(row)

    async def get_incubation(
        self, incubation_id: uuid.UUID, *, for_update: bool = False
    ) -> IncubationRecord | None:
        query = select(KnowbotIncubation).where(KnowbotIncubation.id == incubation_id)
        if for_update:
            query = query.with_for_update()
        row = (
            await self.session.execute(query.execution_options(populate_existing=True))
        ).scalar_one_or_none()
        return None if row is None else _incubation(row)

    async def list_incubations(
        self,
        *,
        mode: str | None = None,
        before: int | None = None,
        latest_limit: int | None = None,
        request_id: uuid.UUID | None = None,
        owner_subject: str | None = None,
        statuses: Collection[str] | None = None,
    ) -> Sequence[IncubationRecord]:
        query = select(KnowbotIncubation).order_by(
            KnowbotIncubation.request_id, KnowbotIncubation.round
        )
        if request_id is not None:
            query = query.where(KnowbotIncubation.request_id == request_id)
        if owner_subject is not None:
            query = query.where(KnowbotIncubation.owner_subject == owner_subject)
        if statuses is not None:
            query = query.where(KnowbotIncubation.status.in_(list(statuses)))
        if mode is not None:
            query = query.where(KnowbotIncubation.mode == mode)
        if before is not None:
            query = query.where(KnowbotIncubation.round < before)
        if latest_limit is not None:
            query = (
                query.order_by(None)
                .order_by(KnowbotIncubation.round.desc())
                .limit(latest_limit)
            )
        rows = (
            await self.session.execute(query.execution_options(populate_existing=True))
        ).scalars()
        return [_incubation(r) for r in rows]

    async def update_incubation(self, incubation_id: uuid.UUID, **changes: Any) -> None:
        unknown = set(changes) - INCUBATION_FIELDS
        if unknown:
            raise ValueError(f"unknown incubation fields: {sorted(unknown)}")
        await self.session.execute(
            update(KnowbotIncubation)
            .where(KnowbotIncubation.id == incubation_id)
            .values(**changes)
        )

    async def add_gaps(
        self, record: IncubationRecord, gaps: list[dict[str, Any]]
    ) -> None:
        from sqlalchemy.dialects.postgresql import insert

        for gap in gaps:
            await self.session.execute(
                insert(KnowbotQuestion)
                .values(
                    id=uuid.uuid4(),
                    incubation_id=record.id,
                    request_id=record.request_id,
                    run_id=record.run_id,
                    question_id=gap["question_id"],
                    case_id="",
                    kind="gap",
                    text=gap["text"],
                    options=list(gap.get("options") or []),
                    allow_free_text=True,
                    asked_at=gap["asked_at"],
                    route="user",
                    proposal=gap.get("proposal"),
                    requests=[],
                )
                .on_conflict_do_nothing(
                    index_elements=["incubation_id", "question_id"],
                    index_where=text("incubation_id IS NOT NULL"),
                )
            )

    async def list_gaps(
        self,
        *,
        request_ids: Collection[uuid.UUID] | None = None,
        incubation_ids: Collection[uuid.UUID] | None = None,
        incubation_id: uuid.UUID | None = None,
        open_only: bool = False,
    ) -> Sequence[QuestionRecord]:
        query = (
            select(KnowbotQuestion)
            .where(KnowbotQuestion.kind == "gap")
            .order_by(KnowbotQuestion.created_at, KnowbotQuestion.question_id)
        )
        if request_ids is not None:
            query = query.where(KnowbotQuestion.request_id.in_(list(request_ids)))
        if incubation_ids is not None:
            query = query.where(KnowbotQuestion.incubation_id.in_(incubation_ids))
        if incubation_id is not None:
            query = query.where(KnowbotQuestion.incubation_id == incubation_id)
        if open_only:
            query = query.where(KnowbotQuestion.answer.is_(None))
        rows = (
            await self.session.execute(query.execution_options(populate_existing=True))
        ).scalars()
        return [_question(r) for r in rows]

    async def add_test_set(self, record: TestSetRecord) -> None:
        self.session.add(
            KnowbotTestSet(
                id=record.id,
                request_id=record.request_id,
                version=record.version,
                cases=record.cases,
                from_test_id=record.from_test_id,
                created_at=record.created_at,
            )
        )
        await self.session.flush()

    # ---------- 工作稿 ----------
    async def get_workdraft(
        self, request_id: uuid.UUID, *, for_update: bool = False
    ) -> WorkdraftRecord | None:
        query = select(KnowbotWorkdraft).where(
            KnowbotWorkdraft.request_id == request_id
        )
        if for_update:
            query = query.with_for_update()
        row = (
            await self.session.execute(query.execution_options(populate_existing=True))
        ).scalar_one_or_none()
        if row is None:
            return None
        record = _workdraft(row)
        if for_update and record.retired_studio_draft:
            raise NotFoundError("No such method draft", code="method_draft_not_found")
        return record

    async def get_method_workdraft(
        self,
        method_id: uuid.UUID,
        *,
        for_update: bool = False,
        unanchored: bool = False,
    ) -> WorkdraftRecord | None:
        query = (
            select(KnowbotWorkdraft)
            .where(KnowbotWorkdraft.method_id == method_id)
            .order_by(
                KnowbotWorkdraft.draft_contract.is_not(None).desc(),
                KnowbotWorkdraft.updated_at.desc(),
                KnowbotWorkdraft.id,
            )
            .limit(1)
        )
        if unanchored:
            query = query.where(KnowbotWorkdraft.request_id.is_(None))
        if for_update:
            query = query.with_for_update()
        row = (
            await self.session.execute(query.execution_options(populate_existing=True))
        ).scalar_one_or_none()
        return None if row is None else _workdraft(row)

    async def list_method_workdrafts(
        self, owner_subject: str
    ) -> Sequence[WorkdraftRecord]:
        rows = (
            await self.session.execute(
                select(KnowbotWorkdraft)
                .where(
                    KnowbotWorkdraft.owner_subject == owner_subject,
                    KnowbotWorkdraft.method_id.is_not(None),
                    KnowbotWorkdraft.draft_contract.is_not(None),
                )
                .order_by(KnowbotWorkdraft.updated_at.desc(), KnowbotWorkdraft.id)
                .execution_options(populate_existing=True)
            )
        ).scalars()
        return [_workdraft(r) for r in rows]

    async def create_workdraft(
        self, *, request_id: uuid.UUID, owner_subject: str, body: dict[str, Any]
    ) -> WorkdraftRecord:
        row = KnowbotWorkdraft(
            id=uuid.uuid4(),
            request_id=request_id,
            owner_subject=owner_subject,
            body=body,
            sources={},
            revision=0,
        )
        self.session.add(row)
        try:
            async with self.session.begin_nested():
                await self.session.flush()
        except IntegrityError as exc:
            raise ConcurrencyConflictError(
                "This knowbot already has its workdraft", code="workdraft_revision"
            ) from exc
        await self.session.refresh(row)
        return _workdraft(row)

    async def retire_method_workdraft(self, current: WorkdraftRecord) -> None:
        # Keep the identity referenced by frozen versions and trial receipts.
        await self.session.execute(
            update(KnowbotWorkdraft)
            .where(KnowbotWorkdraft.id == current.id)
            .values(
                body={},
                sources={},
                data_formats={},
                htn_state=null(),
                parent_gap=null(),
                draft_contract=null(),
                revision=current.revision + 1,
            )
        )
        # The children remain editable; their gap no longer has a working parent.
        await self.session.execute(
            update(KnowbotWorkdraft)
            .where(
                KnowbotWorkdraft.owner_subject == current.owner_subject,
                KnowbotWorkdraft.parent_gap["parent_method_id"].astext
                == str(current.method_id),
                KnowbotWorkdraft.draft_contract.is_not(None),
            )
            .values(parent_gap=null(), revision=KnowbotWorkdraft.revision + 1)
        )

    async def restore_method_workdraft(
        self,
        workdraft_id: uuid.UUID,
        *,
        body: dict[str, Any],
        sources: dict[str, Any],
        revision: int,
        draft_contract: dict[str, Any],
    ) -> None:
        updated = await self.session.execute(
            update(KnowbotWorkdraft)
            .where(
                KnowbotWorkdraft.id == workdraft_id,
                KnowbotWorkdraft.method_id.is_not(None),
                KnowbotWorkdraft.draft_contract.is_(None),
            )
            .values(
                body=body,
                sources=sources,
                revision=revision,
                draft_contract=draft_contract,
                htn_state=null(),
                parent_gap=null(),
            )
        )
        if cast(CursorResult[Any], updated).rowcount != 1:
            raise ConcurrencyConflictError(
                "Retired method draft conflict", code="workdraft_revision"
            )

    async def create_method_workdraft(
        self,
        *,
        method_id: uuid.UUID,
        owner_subject: str,
        body: dict[str, Any],
        draft_contract: dict[str, Any] | None = None,
        htn_state: dict[str, Any] | None = None,
        parent_gap: dict[str, Any] | None = None,
        request_id: uuid.UUID | None = None,
    ) -> WorkdraftRecord:
        row = KnowbotWorkdraft(
            id=uuid.uuid4(),
            request_id=request_id,
            method_id=method_id,
            owner_subject=owner_subject,
            body=body,
            sources={},
            revision=0,
            draft_contract=draft_contract,
            htn_state=htn_state,
            parent_gap=parent_gap,
        )
        self.session.add(row)
        try:
            async with self.session.begin_nested():
                await self.session.flush()
        except IntegrityError as exc:
            raise ConcurrencyConflictError(
                "This method already has its workdraft", code="workdraft_revision"
            ) from exc
        await self.session.refresh(row)
        return _workdraft(row)

    async def update_workdraft(
        self,
        workdraft_id: uuid.UUID,
        *,
        body: dict[str, Any],
        sources: dict[str, Any],
        revision: int,
        data_formats: dict[str, Any] | None = None,
        draft_contract: dict[str, Any] | None = None,
        htn_state: dict[str, Any] | None = None,
        parent_gap: dict[str, Any] | None = None,
        request_id: uuid.UUID | None = None,
        method_id: uuid.UUID | None = None,
    ) -> None:
        values: dict[str, Any] = {
            "body": body,
            "sources": sources,
            "revision": revision,
        }
        if data_formats is not None:
            values["data_formats"] = data_formats
        if draft_contract is not None:
            values["draft_contract"] = draft_contract
        if htn_state is not None:
            values["htn_state"] = htn_state
        if parent_gap is not None:
            values["parent_gap"] = parent_gap
        if request_id is not None:
            values["request_id"] = request_id
        if method_id is not None:
            values["method_id"] = method_id
        updated = await self.session.execute(
            update(KnowbotWorkdraft)
            .where(
                KnowbotWorkdraft.id == workdraft_id,
                or_(
                    KnowbotWorkdraft.method_id.is_(None),
                    KnowbotWorkdraft.draft_contract.is_not(None),
                ),
            )
            .values(**values)
        )
        if cast(CursorResult[Any], updated).rowcount != 1:
            raise ConcurrencyConflictError(
                "Draft no longer editable", code="workdraft_revision"
            )

    async def add_workdraft_entry(
        self,
        *,
        workdraft_id: uuid.UUID,
        kind: str,
        actor_subject: str,
        actor_role: str,
        text: str,
        path: str | None = None,
        suggestion_ref: str | None = None,
    ) -> WorkdraftEntryRecord:
        row = KnowbotWorkdraftRecord(
            id=uuid.uuid4(),
            workdraft_id=workdraft_id,
            kind=kind,
            actor_subject=actor_subject,
            actor_role=actor_role,
            path=path,
            text=text,
            suggestion_ref=suggestion_ref,
        )
        self.session.add(row)
        await self.session.flush()
        await self.session.refresh(row)
        return _entry(row)

    async def list_workdraft_entries(
        self, entry_ids: Collection[uuid.UUID]
    ) -> Sequence[WorkdraftEntryRecord]:
        if not entry_ids:
            return []
        rows = (
            await self.session.execute(
                select(KnowbotWorkdraftRecord).where(
                    KnowbotWorkdraftRecord.id.in_(list(entry_ids))
                )
            )
        ).scalars()
        return [_entry(r) for r in rows]

    async def update_question(self, question: uuid.UUID, **changes: Any) -> None:
        unknown = set(changes) - QUESTION_FIELDS
        if unknown:
            raise ValueError(f"unknown question fields: {sorted(unknown)}")
        await self.session.execute(
            update(KnowbotQuestion)
            .where(KnowbotQuestion.id == question)
            .values(**changes)
        )

    # ---------- 独立作者方法：版本只插，不覆盖 ----------
    async def program_trial_suites(self, owner, request_id, runs):
        if not runs:
            return {}
        trial, suite = FormalTrialBinding, FormalTestSuite
        rows = await self.session.execute(
            select(trial.run_id, trial.request_digest, suite.document)
            .join_from(trial, suite)
            .where(
                trial.run_id.in_(runs),
                suite.owner_subject == owner,
                suite.request_id == request_id,
            )
        )
        return {run: (digest, document) for run, digest, document in rows}

    async def formal_trial_binding(self, run_id):
        row = await self.session.get(FormalTrialBinding, run_id)
        return (row.request_digest, row.suite_id, row.suite_version) if row else None

    async def bind_formal_trial(self, run_id, request_digest, suite_id, version):
        from sqlalchemy.dialects.postgresql import insert

        await self.session.flush()
        await self.session.execute(
            insert(FormalTrialBinding)
            .values(
                run_id=run_id,
                request_digest=request_digest,
                suite_id=suite_id,
                suite_version=version,
            )
            .on_conflict_do_nothing(index_elements=["run_id"])
        )
        if await self.formal_trial_binding(run_id) != (
            request_digest,
            suite_id,
            version,
        ):
            raise ConcurrencyConflictError(
                "Run already bound to another trial request", code="formal_run_conflict"
            )

    async def formal_test_suite(self, owner, request_id, suite_id, version):
        row = await self.session.get(FormalTestSuite, (suite_id, version))
        if row is None or row.owner_subject != owner or row.request_id != request_id:
            return None
        return row.document

    async def freeze_formal_test_suite(self, owner, request_id, document):
        suite_id = uuid.UUID(document["suite_id"])
        version = document["version"]
        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"knowlab-formal-suite:{suite_id}"},
        )
        stats = (
            await self.session.execute(
                select(
                    func.max(FormalTestSuite.version),
                    func.bool_and(
                        (FormalTestSuite.owner_subject == owner)
                        & (FormalTestSuite.request_id == request_id)
                    ),
                ).where(FormalTestSuite.suite_id == suite_id)
            )
        ).one()
        if stats[1] is False:
            raise ConcurrencyConflictError(
                "Test suite belongs to another author request",
                code="formal_suite_conflict",
            )
        prior = (
            await self.session.get(FormalTestSuite, (suite_id, version))
            if version <= (stats[0] or 0)
            else None
        )
        if prior is not None:
            if prior.document != document or prior.digest != document["digest"]:
                raise ConcurrencyConflictError(
                    "A frozen test suite cannot change", code="formal_suite_conflict"
                )
            return
        if version != (stats[0] or 0) + 1:
            raise ConcurrencyConflictError(
                "Freeze the next test suite version", code="formal_suite_conflict"
            )
        self.session.add(
            FormalTestSuite(
                suite_id=suite_id,
                version=version,
                owner_subject=owner,
                request_id=request_id,
                digest=document["digest"],
                document=document,
            )
        )
        await self.session.flush()

    async def lock_method(self, method_id: uuid.UUID) -> None:
        # Also serializes first creation, when no row exists yet.
        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"knowlab-method:{method_id}"},
        )

    async def method_owner(self, method_id: uuid.UUID) -> str | None:
        return (
            await self.session.execute(
                select(KnowbotMethod.owner_subject).where(KnowbotMethod.id == method_id)
            )
        ).scalar_one_or_none()

    async def create_method(self, method_id: uuid.UUID, owner_subject: str) -> None:
        self.session.add(KnowbotMethod(id=method_id, owner_subject=owner_subject))
        await self.session.flush()

    async def method_head(self, method_id: uuid.UUID) -> int:
        return int(
            (
                await self.session.execute(
                    select(func.max(KnowbotMethodVersion.version)).where(
                        KnowbotMethodVersion.method_id == method_id
                    )
                )
            ).scalar_one_or_none()
            or 0
        )

    async def method_version(
        self, method_id: uuid.UUID, version: int
    ) -> MethodVersionRecord | None:
        result = (
            await self.session.execute(
                select(KnowbotMethodVersion, KnowbotMethod.owner_subject)
                .join(KnowbotMethod)
                .where(
                    KnowbotMethodVersion.method_id == method_id,
                    KnowbotMethodVersion.version == version,
                )
            )
        ).first()
        if result is None:
            return None
        row, owner = result
        return MethodVersionRecord(
            method_id=row.method_id,
            version=row.version,
            owner_subject=owner,
            digest=row.digest,
            command_digest=row.command_digest,
            definition=row.definition,
            provenance=row.provenance,
            source_workdraft_id=row.source_workdraft_id,
            created_at=row.created_at,
        )

    async def insert_method_version(
        self,
        *,
        method_id: uuid.UUID,
        version: int,
        digest: str,
        command_digest: str,
        definition: dict[str, Any],
        provenance: dict[str, Any],
        source_workdraft_id: uuid.UUID,
    ) -> None:
        self.session.add(
            KnowbotMethodVersion(
                method_id=method_id,
                version=version,
                digest=digest,
                command_digest=command_digest,
                definition=definition,
                provenance=provenance,
                source_workdraft_id=source_workdraft_id,
            )
        )
        await self.session.flush()

    async def list_methods(
        self, owner_subject: str, *, limit: int, offset: int, formal_only: bool = False
    ) -> Sequence[dict[str, Any]]:
        latest = (
            select(
                KnowbotMethodVersion.method_id,
                func.max(KnowbotMethodVersion.version).label("version"),
            )
            .group_by(KnowbotMethodVersion.method_id)
            .subquery()
        )
        method_kind = (
            case(
                {"direct": "tool", "orchestration": "expert"},
                value=KnowbotMethodVersion.definition["procedure"]["kind"].as_string(),
            )
            if formal_only
            else KnowbotMethodVersion.provenance["method_kind"].as_string()
        )
        rows = (
            await self.session.execute(
                select(
                    KnowbotMethod.id,
                    KnowbotMethod.created_at,
                    latest.c.version,
                    KnowbotMethodVersion.digest,
                    method_kind.label("method_kind"),
                    func.coalesce(
                        KnowbotMethodVersion.definition["capability_declaration"][
                            "title"
                        ].as_string(),
                        KnowbotMethodVersion.definition["title"].as_string(),
                        KnowbotMethodVersion.definition["step"]["title"].as_string(),
                    ).label("title"),
                    func.coalesce(
                        KnowbotMethodVersion.definition["capability_declaration"][
                            "purpose"
                        ].as_string(),
                        KnowbotMethodVersion.definition["procedure"].as_string(),
                        KnowbotMethodVersion.definition["step"]["does"].as_string(),
                    ).label("summary"),
                )
                .join(latest, latest.c.method_id == KnowbotMethod.id)
                .join(
                    KnowbotMethodVersion,
                    (KnowbotMethodVersion.method_id == latest.c.method_id)
                    & (KnowbotMethodVersion.version == latest.c.version),
                )
                .where(KnowbotMethod.owner_subject == owner_subject)
                .where(
                    (
                        (
                            func.coalesce(
                                KnowbotMethodVersion.definition["contract"].as_string(),
                                "",
                            )
                            == "knowlab/formal-method/v1"
                        )
                        & (
                            KnowbotMethodVersion.provenance["variant"]["variant_of"][
                                "method_id"
                            ]
                            .as_string()
                            .is_(None)
                        )
                    )
                    if formal_only
                    else (
                        func.coalesce(
                            KnowbotMethodVersion.definition["contract"].as_string(), ""
                        )
                        != "knowlab/formal-method/v1"
                    )
                )
                .order_by(KnowbotMethod.created_at.desc(), KnowbotMethod.id)
                .limit(limit)
                .offset(offset)
            )
        ).mappings()
        return [dict(row) for row in rows]

    async def list_variants_of_method(
        self,
        owner_subject: str,
        parent_method_id: uuid.UUID,
        parent_version: int | None = None,
    ) -> Sequence[MethodVersionRecord]:
        base_filter = [
            KnowbotMethod.owner_subject == owner_subject,
            KnowbotMethodVersion.provenance["variant"]["variant_of"][
                "method_id"
            ].as_string()
            == str(parent_method_id),
        ]
        if parent_version is not None:
            base_filter.append(
                KnowbotMethodVersion.provenance["variant"]["variant_of"][
                    "version"
                ].as_integer()
                == parent_version
            )
        latest = (
            select(
                KnowbotMethodVersion.method_id,
                func.max(KnowbotMethodVersion.version).label("version"),
            )
            .join(KnowbotMethod, KnowbotMethod.id == KnowbotMethodVersion.method_id)
            .where(*base_filter)
            .group_by(KnowbotMethodVersion.method_id)
            .subquery()
        )
        rows = (
            await self.session.execute(
                select(KnowbotMethodVersion, KnowbotMethod.owner_subject)
                .join(KnowbotMethod, KnowbotMethod.id == KnowbotMethodVersion.method_id)
                .join(
                    latest,
                    (KnowbotMethodVersion.method_id == latest.c.method_id)
                    & (KnowbotMethodVersion.version == latest.c.version),
                )
                .order_by(
                    KnowbotMethodVersion.created_at.asc(),
                    KnowbotMethodVersion.method_id.asc(),
                )
            )
        ).all()
        return [
            MethodVersionRecord(
                method_id=row.method_id,
                version=row.version,
                owner_subject=owner,
                digest=row.digest,
                command_digest=row.command_digest,
                definition=row.definition,
                provenance=row.provenance,
                source_workdraft_id=row.source_workdraft_id,
                created_at=row.created_at,
            )
            for row, owner in rows
        ]
