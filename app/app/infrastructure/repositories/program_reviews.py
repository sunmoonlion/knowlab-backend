"""Author decisions are serialized by the same request lock as grant withdrawal."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import ConcurrencyConflictError
from app.domain.knowbots.program_review import ReviewScope


class SqlProgramReviews:
    session: AsyncSession

    async def program_review(self, grant_id: UUID) -> ReviewScope | None:
        result = await self.session.execute(
            text("""
              SELECT id, grant_id, deadline, request_version, workdraft_id, revision,
                     original, candidate, closed_at
              FROM knowbot_program_review WHERE grant_id=:grant
              ORDER BY sequence DESC LIMIT 1
            """),
            {"grant": grant_id},
        )
        row = result.mappings().one_or_none()
        return ReviewScope.model_validate(dict(row)) if row else None

    async def open_program_review(self, scope: ReviewScope) -> None:
        await self.session.execute(
            text("""
              INSERT INTO knowbot_program_review
                (id, grant_id, deadline, request_version,
                 workdraft_id, revision, original, candidate)
              VALUES (:id, :grant_id, :deadline, :request_version,
                      :workdraft_id, :revision,
                      CAST(:original AS jsonb), CAST(:candidate AS jsonb))
            """),
            dict(
                scope.model_dump(exclude={"original", "candidate", "closed_at"}),
                original=scope.original.model_dump_json(),
                candidate=scope.candidate.model_dump_json(),
            ),
        )

    async def close_program_review(self, review_id: UUID) -> None:
        result = await self.session.execute(
            text("""
               UPDATE knowbot_program_review SET closed_at=clock_timestamp()
               WHERE id=:id AND closed_at IS NULL RETURNING id
            """),
            {"id": review_id},
        )
        if result.scalar_one_or_none() is None:
            raise ConcurrencyConflictError(
                "Review changed", code="program_review_changed"
            )
