"""Returning to a studio must not adopt a proposal, fork a draft or rerun a test."""

from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID

from sqlalchemy import text

from app.application.dto.visit_snapshot import Snapshot, Visitor, selected
from app.application.errors.exceptions import NotFoundError
from app.domain.security import Principal
from app.infrastructure.repositories.grant_index import read_grants
from app.infrastructure.storage.postgres import get_postgres

PAGES = (
    r"(?:dashboard|knowledge|methods|studio(?:/[0-9a-fA-F-]{36})?"
    r"|authorizations/[0-9a-f-]{36})"
)
SELECTORS = {
    "method",
    "method_id",
    "version",
    "revision",
    "method_kind",
    "execution",
    "run",
}


async def inspect_position(
    p: Principal | Visitor, page: str, selectors: dict[str, str]
) -> Snapshot:
    if page.startswith("authorizations/"):
        if selectors:
            raise NotFoundError()
        pin = sha256(page.split("/")[1].encode()).hexdigest()
        async with get_postgres().session_factory() as db:
            result = await read_grants(db, p.subject, datetime.now(UTC), None, 1, pin)
        if not result.items:
            raise NotFoundError()
        return selected(
            result.items[0].revision, "authorization", UUID(page.split("/")[1]), None
        )
    if not page.startswith("studio/"):
        return Snapshot("home")
    try:
        method = UUID(page.split("/")[1])
    except ValueError:
        raise NotFoundError() from None
    async with get_postgres().session_factory() as db:
        row = (
            await db.execute(
                text("""
          SELECT coalesce(w.revision,0),w.body->>'name'
          FROM knowbot_method m LEFT JOIN knowbot_workdraft w
            ON w.method_id=m.id AND w.owner_subject=m.owner_subject
          WHERE m.id=:method AND m.owner_subject=:owner
        """),
                dict(method=method, owner=p.subject),
            )
        ).one_or_none()
        if row is None:
            raise NotFoundError()
        return selected(row[0], "method", method, row[1])
