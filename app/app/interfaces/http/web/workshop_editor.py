"""Tool ③ edits a candidate in place. Only the author can register or bind it."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Cookie, Depends, Response

from app.application.dto.shared_preferences import identity_digest
from app.application.errors.exceptions import ServiceUnavailableError, UnauthorizedError
from app.application.services.workshop_editor import WorkshopEditor
from app.domain.knowbots.tool_candidate import AdoptProgram, EditProgram, ResolveProgram
from app.domain.security import BrowserSession
from app.infrastructure.external.workshop_editor import WorkshopEditorClient
from app.interfaces.endpoints.knowbot_routes import FormalMethods, ItemId
from app.interfaces.http.middleware.auth import (
    get_web_browser_session,
    web_auth_service,
)
from core.config import get_settings

router = APIRouter(prefix="/web/v1/method-drafts/{method_id}/program-editor")
Login = Annotated[BrowserSession, Depends(get_web_browser_session)]
SessionId = Annotated[
    str, Cookie(alias=get_settings().browser_profile("web").session_cookie_name)
]


async def editor(
    method_id: ItemId,
    login: Login,
    sid: SessionId,
    methods: FormalMethods,
    response: Response,
):
    response.headers["Cache-Control"] = "private, no-store"
    principal = login.principal
    settings = get_settings()
    if (
        not principal.actor_id
        or not principal.session_epoch
        or principal.surface != "web"
        or principal.app != settings.app_slug
    ):
        raise UnauthorizedError()
    audience = settings.knowbench_user_audience.strip()
    if not audience or not settings.knowbench_internal_url:
        raise ServiceUnavailableError(code="workshop_unconfigured")

    async def token():
        if await web_auth_service.get_browser_session(sid) != login:
            raise UnauthorizedError()
        return await web_auth_service.user_token(sid, audience=audience)

    client = WorkshopEditorClient(
        settings.knowbench_internal_url,
        token,
        identity_digest(principal.issuer, principal.subject),
    )
    yield WorkshopEditor(methods, client, principal.subject, method_id)
    if await web_auth_service.get_browser_session(sid) != login:
        raise UnauthorizedError()


Editor = Annotated[WorkshopEditor, Depends(editor, scope="function")]


@router.get("/originals")
async def program_originals(svc: Editor, revision: int, after: UUID | None = None):
    """List the author's one-use selections in step ④. No file content crosses apps."""
    return await svc.originals(revision, after)


@router.post("")
async def program_candidate(svc: Editor, body: EditProgram):
    """Resume, edit or test one tool candidate without writing a method binding."""
    return await svc.edit(body)


@router.post("/adoptions")
async def adopt_program(svc: Editor, body: AdoptProgram):
    """The author confirms this trial, interface and binding under one operation ID."""
    return await svc.adopt(body)


@router.post("/bindings")
async def finish_binding(svc: Editor, body: ResolveProgram):
    """Resolve an interrupted registration against the revision now on screen."""
    return await svc.resolve(body)
