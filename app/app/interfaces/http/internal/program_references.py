"""The shared center lists the signed-in author's tool drafts for a program."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Path, Query, Response

from app.application.dto.shared_preferences import identity_digest
from app.application.errors.exceptions import ForbiddenError
from app.domain.knowbots.formal_method_admission import ProgramDraftLinks
from app.infrastructure.repositories.program_references import referencing_drafts
from app.interfaces.http.internal.center_owner import Database, exchanged_user
from app.interfaces.http.internal.host_guard import internal_host_only
from core.config import get_settings

router = APIRouter(
    prefix="/internal/v1/knowlab", dependencies=[Depends(internal_host_only)]
)


@router.get("/programs/{source_id}/{version}/drafts")
async def program_drafts(
    session: Database,
    response: Response,
    source_id: UUID,
    version: Annotated[int, Path(ge=1, le=2147483647)],
    digest: Annotated[str, Query(pattern=r"^sha256:[a-f0-9]{64}$")],
    after: UUID | None = None,
    authorization: str = Header(default=""),
    x_owner_digest: str = Header(default=""),
) -> ProgramDraftLinks:
    """KnowBench may look up titles and revisions, never request a subject."""
    response.headers["Cache-Control"] = "private, no-store"
    author = await exchanged_user(
        session, authorization, x_owner_digest, get_settings().knowbench_user_audience
    )
    if not author:
        raise ForbiddenError()
    inventory, rows = await referencing_drafts(
        session, author.subject, source_id, version, digest, after
    )
    return ProgramDraftLinks(
        source_id=source_id,
        version=version,
        digest=digest,
        owner_digest=identity_digest(author.issuer, author.subject),
        inventory=inventory,
        items=rows[:12],
        after=rows[11].method_id if len(rows) > 12 else None,
    )
