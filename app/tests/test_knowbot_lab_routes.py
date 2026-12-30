"""工坊停用旧知识库列表，未配置模型时在孵化前拦截。"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

import app.interfaces.http.middleware.auth as auth_middleware
from app.application.services.knowbot_board import KnowbotBoard
from app.application.services.knowbot_incubation import KnowbotIncubationService
from app.application.services.knowbot_proposals import KnowbotProposalService
from app.application.services.knowbot_service import KnowbotCreationService
from app.application.services.knowbot_workdraft import KnowbotWorkdraftService
from app.domain.knowbots.drafts import KnowbotRequestIn
from app.interfaces.endpoints import knowbot_routes
from app.main import app
from tests.knowbot_fakes import (
    OWNER,
    FakeIncubator,
    FakeRuntime,
    own_computer,
    request_body,
)
from tests.test_auth_routes_security import FakeAuthService, session
from tests.test_knowbot_workdraft_routes import WEB, WEB_SID, client

HANDBACK: dict[str, Any] = {
    "sources": [
        {"path": "steps/scan/title", "kind": "proposal"},
        {"path": "steps/scan/why", "kind": "proposal"},
    ],
    "suggestions": [
        {
            "id": "s1",
            "path": "steps/scan/title",
            "op": "set",
            "value": "数据摸底",
            "reason": "起个名字",
        },
        {
            "id": "s2",
            "path": "steps/scan/why",
            "op": "set",
            "value": "先看手上有什么",
            "reason": "写明为什么",
        },
    ],
}


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch):
    from tests.test_formal_method_service import Repository

    repo, runtime, incubator = Repository(), FakeRuntime(), FakeIncubator()
    own_computer(repo)
    svc = KnowbotCreationService(repo, runtime)
    web = FakeAuthService({"member": session("web", "profile:read")})
    admin = FakeAuthService({"admin": session("admin", "knowlab:admin")})
    monkeypatch.setattr(auth_middleware, "web_auth_service", web)
    monkeypatch.setattr(auth_middleware, "admin_auth_service", admin)

    app.dependency_overrides[knowbot_routes.service] = lambda: svc
    app.dependency_overrides[knowbot_routes.workdraft_service] = lambda: (
        KnowbotWorkdraftService(repo)
    )
    app.dependency_overrides[knowbot_routes.incubation_service] = lambda: (
        KnowbotIncubationService(repo, incubator, runtime)
    )
    app.dependency_overrides[knowbot_routes.board_service] = lambda: KnowbotBoard(repo)
    app.dependency_overrides[knowbot_routes.proposal_service] = lambda: (
        KnowbotProposalService(repo)
    )
    yield svc, runtime, incubator
    app.dependency_overrides.clear()


async def _mine(svc: KnowbotCreationService, owner: str = OWNER):
    return await svc.submit(
        owner,
        KnowbotRequestIn.model_validate(request_body(mode="self", budget_limit=None)),
    )


async def test_library_has_no_lab_proxy_even_for_members(wired) -> None:
    async with client() as c:
        c.cookies.set(WEB_SID, "member")
        assert (await c.get("/api/web/v1/knowbot-library")).status_code == 404


async def test_no_model_key_is_said_before_starting(wired) -> None:
    svc, runtime, incubator = wired
    request = await _mine(svc)
    base = f"/api/web/v1/knowbot-requests/{request.id}/workdraft"
    from app.application.services.method_drafts import HandoffSeedIn, MethodDraftService

    await MethodDraftService(svc.repo).create_from_handoff(
        OWNER,
        HandoffSeedIn(title="核验", goal="核验"),
        method_id=uuid.uuid4(),
        request_id=request.id,
    )
    runtime.key_ready = False
    async with client() as c:
        c.cookies.set(WEB_SID, "member")
        listed = await c.get(f"{base}/computers")
        assert listed.json()["model_key"] is False
        refused = await c.post(
            f"{base}/incubations",
            json={"action": "draft", "selection_revision": 1, "budget_limit": "0.75"},
            headers=WEB,
        )
        assert (refused.status_code, refused.json()["code"]) == (
            409,
            "model_key_missing",
        )
        no_report = await c.post(
            f"{base}/incubations",
            json={"action": "revise", "instruction": "照报告改", "with_test": True},
            headers=WEB,
        )
        assert no_report.status_code == 422
    assert incubator.started == []
