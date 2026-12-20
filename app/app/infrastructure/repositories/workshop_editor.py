"""Called under the existing per-method lock, never across a runtime request."""

import json
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import ConcurrencyConflictError
from app.application.ports.workshop_editor import State, ToolCandidate


class SqlToolCandidates:
    session: AsyncSession

    async def tool_candidate(
        self, workdraft_id: UUID, *, operation: UUID | None = None
    ) -> ToolCandidate | None:
        row = (
            (
                await self.session.execute(
                    text("""
            SELECT draft_id,workdraft_id,state,operation_id,intent,registered,
                   bound_revision
            FROM knowbot_tool_candidate WHERE workdraft_id=:work AND
            (CASE WHEN CAST(:operation AS uuid) IS NULL
                THEN state IN ('editing','registering','registered')
                ELSE operation_id=:operation END)
        """),
                    dict(work=workdraft_id, operation=operation),
                )
            )
            .mappings()
            .one_or_none()
        )
        return ToolCandidate(**row) if row else None

    async def save_tool_candidate(
        self, row: ToolCandidate, *, previous: State | None
    ) -> None:
        if previous is None:
            statement = text("""
                INSERT INTO knowbot_tool_candidate (workdraft_id,draft_id,state)
                VALUES (:work,:draft,'editing') RETURNING draft_id
            """)
        else:
            statement = text("""
                UPDATE knowbot_tool_candidate SET state=:state,operation_id=:operation,
                    intent=CAST(:intent AS jsonb),registered=CAST(:registered AS jsonb),
                    bound_revision=:revision,updated_at=clock_timestamp()
                WHERE workdraft_id=:work AND draft_id=:draft AND state=:previous
                RETURNING draft_id
            """)
        try:
            ok = await self.session.scalar(
                statement,
                dict(
                    work=row.workdraft_id,
                    draft=row.draft_id,
                    previous=previous,
                    state=row.state,
                    operation=row.operation_id,
                    intent=json.dumps(row.intent) if row.intent else None,
                    registered=json.dumps(row.registered) if row.registered else None,
                    revision=row.bound_revision,
                ),
            )
        except IntegrityError as exc:
            if getattr(exc.orig, "sqlstate", None) != "23505":
                raise
            ok = None
        if not ok:
            raise ConcurrencyConflictError(
                "Review the original program candidate", code="tool_candidate_changed"
            )
