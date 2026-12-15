"""Record verified loss of a job without erasing the previous operator."""

from sqlalchemy import text

from app.domain.security import Principal
from app.domain.security.staff_policy import VERSION
from app.infrastructure.storage.postgres import get_postgres

RELEASE = """
WITH lost AS (
    SELECT a.* FROM knowbot_assignment_event a
    JOIN knowbot_request r ON r.id=a.request_id
    WHERE a.actor_id=:actor AND a.action='claim' AND a.expires_at>now()
      AND (a.actor_epoch IS DISTINCT FROM :epoch OR
           NOT a.job=ANY(CAST(:jobs AS text[])))
      AND NOT EXISTS (
        SELECT FROM knowbot_assignment_event b
        WHERE b.item_id=a.item_id AND b.revision>a.revision
      )
    ORDER BY r.id FOR UPDATE OF r
)
INSERT INTO knowbot_assignment_event (
    operation_id, request_id, item_id, stage, basis_id, source_revision, revision,
    action, actor_id, actor_epoch, job, policy_version, reason, occurred_at, expires_at
)
SELECT gen_random_uuid(), request_id, item_id, stage, basis_id, source_revision,
       revision+1, 'revoked', actor_id, actor_epoch, job, :policy,
       'staff_access_revoked', clock_timestamp(), expires_at FROM lost
ON CONFLICT (item_id, revision) DO NOTHING
"""


async def release_revoked(actor: Principal, roles: tuple[str, ...]) -> None:
    async with get_postgres().session_factory() as session, session.begin():
        await session.execute(
            text(RELEASE),
            {
                "actor": actor.actor_id,
                "epoch": actor.session_epoch,
                "jobs": list(roles),
                "policy": VERSION,
            },
        )
