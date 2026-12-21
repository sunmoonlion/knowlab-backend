"""创意到专家的接口（SDD 0037）：会话与权限、所有者隔离、CSRF、两端的栏与详情页、
用户看的不带内部字段。"""

from __future__ import annotations

from uuid import uuid4

import httpx
import pytest

import app.interfaces.http.middleware.auth as auth_middleware
from app.application.services.knowbot_board import KnowbotBoard
from app.application.services.knowbot_deliveries import KnowbotDeliveryService
from app.application.services.knowbot_experts import KnowbotExpertService
from app.application.services.knowbot_platform import KnowbotPlatformService
from app.application.services.knowbot_proposals import KnowbotProposalService
from app.application.services.knowbot_questions import KnowbotQuestionService
from app.application.services.knowbot_service import KnowbotCreationService
from app.application.services.knowbot_workdraft import KnowbotWorkdraftService
from app.domain.knowbots.delivery import DeliverySubmitIn
from app.domain.knowbots.drafts import KnowbotRequestIn
from app.domain.knowbots.lifecycle import UserReviewIn
from app.domain.knowbots.test_run import CONTRACT, CaseOutputsV1
from app.interfaces.endpoints import knowbot_routes
from app.main import app
from tests.knowbot_fakes import (
    COMPUTER,
    COMPUTER_ROOT,
    OWNER,
    FakeKnowbaseDelivery,
    FakeKnowmart,
    FakeRuntime,
    MemoryKnowlab,
    accepted_request,
    authorize_test,
    entrusted_draft,
    manifest,
    own_computer,
    platform_draft,
    request_body,
    result,
    user_token,
    waiting,
)
from tests.staff_fixtures import assign_case, directory, staff_login
from tests.test_auth_routes_security import FakeAuthService, session

CSRF = "csrf-token-with-at-least-thirty-two-characters"
WEB = {"Origin": "http://localhost:3000", "X-CSRF-Token": CSRF}
ADMIN = {"Origin": "http://localhost:5173", "X-CSRF-Token": CSRF}
WEB_SID = "sunmoonai_knowlab_web_sid"
ADMIN_SID = "sunmoonai_knowlab_admin_sid"
ALL_CLEAR = {
    "checks": {c: {"ok": True, "note": ""} for c in ("C-L5", "C-L2", "C-L1")},
    "accepted": True,
}
START = {"timeout_seconds": 600}  # 上限是作者在授权里设的（decisions ⑯）


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch):
    from tests.knowbot_fakes import distinct_accounts

    monkeypatch.setattr(knowbot_routes, "check_lab_relationship", distinct_accounts)
    repo, runtime, knowmart = MemoryKnowlab(), FakeRuntime(), FakeKnowmart()
    own_computer(repo)  # 平台测试在作者的电脑上跑（decisions ⑯）
    asks = KnowbotQuestionService(repo, runtime)
    svc = KnowbotCreationService(repo, runtime, on_refresh=asks.resend)
    experts = KnowbotExpertService(repo, knowmart)
    knowbase = FakeKnowbaseDelivery()
    deliveries = KnowbotDeliveryService(
        repo,
        knowmart,
        knowbase,
        KnowbotCreationService(repo, runtime, knowbase=knowbase),
        experts,
    )
    web = FakeAuthService({"member": session("web", "profile:read")})
    directory(monkeypatch, "incubation", "testing", "delivery", "manager")
    admin = FakeAuthService(
        {
            "incubation": staff_login(
                session("admin"), "incubation", subject="operator"
            ),
            "other": staff_login(
                session("admin").model_copy(
                    update={
                        "principal": session("admin").principal.model_copy(
                            update={"actor_id": uuid4()}
                        )
                    }
                ),
                "incubation",
                subject="other",
            ),
            "testing": staff_login(session("admin"), "testing", subject="operator"),
            "delivery": staff_login(
                session("admin"), "delivery", subject="delivery-reviewer"
            ),
            "manager": staff_login(session("admin"), "manager"),
            "no-scope": session("admin", "knowlab:admin"),
        }
    )
    monkeypatch.setattr(auth_middleware, "web_auth_service", web)
    monkeypatch.setattr(auth_middleware, "admin_auth_service", admin)
    from app.application.services.formal_methods import FormalMethodService

    app.dependency_overrides[knowbot_routes.formal_service] = lambda: (
        FormalMethodService(repo, runtime)
    )
    app.dependency_overrides[knowbot_routes.service] = lambda: svc
    app.dependency_overrides[knowbot_routes.expert_service] = lambda: experts
    app.dependency_overrides[knowbot_routes.delivery_service] = lambda: deliveries
    app.dependency_overrides[knowbot_routes.get_web_knowbase_token_provider] = lambda: (
        user_token
    )
    app.dependency_overrides[knowbot_routes.board_service] = lambda: KnowbotBoard(
        repo, knowbase=knowbase
    )
    app.dependency_overrides[knowbot_routes.question_service] = lambda: asks
    app.dependency_overrides[knowbot_routes.platform_service] = lambda: (
        KnowbotPlatformService(repo)
    )
    app.dependency_overrides[knowbot_routes.proposal_service] = lambda: (
        KnowbotProposalService(repo)
    )
    app.dependency_overrides[knowbot_routes.workdraft_service] = lambda: (
        KnowbotWorkdraftService(repo)
    )
    yield svc, repo, runtime, knowmart
    app.dependency_overrides.clear()


def client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    )


QUEUE = "/api/admin/v1/knowbot-assignments"


async def claim(c, stage, kind=None):
    response = await c.get(QUEUE, params={"view": "available", "column": stage})
    [item] = [i for i in response.json()["items"] if not kind or i["kind"] == kind]
    body = {key: item[key] for key in ("item_id", "revision")}
    body.update(action="claim", operation_id=str(uuid4()))
    response = await c.post(QUEUE + "/" + item["request_id"], headers=ADMIN, json=body)
    assert response.status_code == 200, response.text
    c.headers["X-Lab-Assignment"] = response.json()["operation_id"]
    return item, body


async def _testing(svc: KnowbotCreationService, owner: str = OWNER):
    if owner != OWNER:
        own_computer(svc.repo, owner)  # type: ignore[arg-type]
    request = await accepted_request(svc, owner)
    draft = await entrusted_draft(svc, str(request.id), manifest())
    await svc.review_rules(str(draft.id), "admin-1")
    test = await svc.start_test(str(draft.id), budget_limit="20", timeout_seconds=600)
    return request, draft, test


@pytest.mark.asyncio
async def test_admin_routes_need_a_selected_job_and_not_a_web_session(wired) -> None:
    board = "/api/admin/v1/knowbot-board/acceptance"
    async with client() as c:
        assert (await c.get(board)).status_code == 401
        c.cookies.set(WEB_SID, "member")
        assert (await c.get(board)).status_code == 401
        c.cookies.set(ADMIN_SID, "no-scope")
        assert (await c.get(board)).status_code == 403
        c.cookies.set(ADMIN_SID, "incubation")
        assert (await c.get(board)).status_code == 200
        bad = await c.get("/api/admin/v1/knowbot-board/nope")
        assert bad.status_code == 403


@pytest.mark.asyncio
async def test_manager_cannot_do_operational_work(wired) -> None:
    """管理和分派职责不会授予受理、测试及交付权限。"""
    svc, repo, *_ = wired
    request, draft, test = await _testing(svc)
    async with client() as c:
        c.cookies.set(ADMIN_SID, "manager")
        assert (await c.get("/api/admin/v1/knowbot-counts")).status_code == 200
        req = f"/api/admin/v1/knowbot-requests/{request.id}"
        drafts = f"/api/admin/v1/knowbot-drafts/{draft.id}"
        expert = "/api/admin/v1/knowbot-experts/00000000-0000-4000-8000-000000000000"
        delivery = (
            "/api/admin/v1/knowbot-deliveries/00000000-0000-4000-8000-000000000000"
        )
        for path, body in [
            (f"{req}/versions/1/acceptance", ALL_CLEAR),
            (f"{req}/hand-back", None),
            (f"{drafts}/rules-review", None),
            (f"{drafts}/review-request", None),
            (f"/api/admin/v1/knowbot-tests/{test.id}/reset", None),
            (f"{expert}/return", None),
            (f"{delivery}/review", {"approved": True}),
            (f"{delivery}/rerun", None),
            (f"{delivery}/deliver", None),
            (f"{expert}/stop", {"reason": "x"}),
        ]:
            refused = await c.post(path, json=body, headers=ADMIN)
            assert refused.status_code == 403, path
        c.cookies.set(ADMIN_SID, "testing")
        await claim(c, "tests")
        refreshed = await c.post(
            f"/api/admin/v1/knowbot-tests/{test.id}/refresh", headers=ADMIN
        )
        assert refreshed.status_code == 200, refreshed.text


@pytest.mark.asyncio
async def test_the_whole_life_through_the_api(wired, monkeypatch, tmp_path) -> None:
    svc, repo, runtime, knowmart = wired
    async with client() as c:
        c.cookies.set(WEB_SID, "member")
        request_id = str(
            (
                await svc.submit(OWNER, KnowbotRequestIn.model_validate(request_body()))
            ).id
        )

        # 受理
        c.cookies.set(ADMIN_SID, "incubation")
        counts = "/api/admin/v1/knowbot-counts"
        assert (await c.get(counts)).json()["counts"]["acceptance"] == 0
        await claim(c, "acceptance")
        assert (await c.get(counts)).json()["counts"]["acceptance"] == 1
        [pending] = (await c.get("/api/admin/v1/knowbot-board/acceptance")).json()[
            "items"
        ]
        assert (pending["category"], pending["version"]) == ("pending", 1)
        assert pending["idea"]["kind"] == "six_questions"
        url = f"/api/admin/v1/knowbot-requests/{request_id}/versions/1/acceptance"
        half = {**ALL_CLEAR, "accepted": False}
        assert (await c.post(url, json=half, headers=ADMIN)).status_code == 422
        accepted = await c.post(url, json=ALL_CLEAR, headers=ADMIN)
        assert accepted.status_code == 201
        assert (await c.post(url, json=ALL_CLEAR, headers=ADMIN)).status_code == 404

        # 孵化
        await claim(c, "incubation")
        [todo] = (await c.get("/api/admin/v1/knowbot-board/incubation")).json()["items"]
        assert (todo["category"], todo["latest_accepted"]) == ("todo", 1)
        made = await platform_draft(svc, request_id, manifest())
        assert (made.version, made.revision) == ("1", 1)
        draft_id = str(made.id)
        base = f"/api/admin/v1/knowbot-drafts/{draft_id}"
        asked = await c.post(f"{base}/review-request", headers=ADMIN)
        assert asked.status_code == 204

        await svc.answer_user_review(OWNER, draft_id, UserReviewIn(ok=True))

        # 测试
        c.cookies.set(ADMIN_SID, "testing")
        assert (
            await c.post(f"{base}/test", json=START, headers=ADMIN)
        ).status_code == 404
        assert not runtime.started
        await authorize_test(svc, made)
        await claim(c, "tests")
        early = await c.post(f"{base}/test", json=START, headers=ADMIN)
        assert early.status_code == 409 and early.json()["code"] == "rules_not_reviewed"
        c.cookies.set(ADMIN_SID, "delivery")
        await claim(c, "delivery", "rules")
        assert (await c.post(f"{base}/rules-review", headers=ADMIN)).status_code == 204
        c.cookies.set(ADMIN_SID, "testing")
        [to_start] = (await c.get("/api/admin/v1/knowbot-board/tests")).json()["items"]
        assert to_start["category"] == "to_start"
        assert to_start["draft"]["rules_reviewed_by"] == "delivery-reviewer"
        assert to_start["draft"]["blocked"] is None
        started = await c.post(f"{base}/test", json=START, headers=ADMIN)
        assert started.status_code == 201
        test = started.json()["test"]
        assert (test["number"], test["status"]) == (1, "queued")
        runtime.results[test["run_id"]] = result(test["run_id"], "passed")
        refreshed = await c.post(
            f"/api/admin/v1/knowbot-tests/{test['test_id']}/refresh", headers=ADMIN
        )
        assert refreshed.json()["test"]["status"] == "passed"

        # 交付：交回 → 用户同意 → 运营审核 → 交 knowmart
        c.cookies.set(ADMIN_SID, "delivery")
        await claim(c, "delivery", "return")
        [expert] = (await c.get("/api/admin/v1/knowbot-board/delivery")).json()["items"]
        assert (expert["category"], expert["version"], expert["test_number"]) == (
            "to_return",
            1,
            1,
        )
        ebase = f"/api/admin/v1/knowbot-experts/{expert['expert_id']}"
        assert (await c.post(f"{ebase}/return", headers=ADMIN)).status_code == 200
        await app.dependency_overrides[knowbot_routes.delivery_service]().submit(
            OWNER,
            expert["expert_id"],
            DeliverySubmitIn(listing="self", authorize_reviewer=True),
            user_token,
        )
        assert not (await c.get(QUEUE, params={"view": "available"})).json()["items"]
        [delivery_id] = repo.deliveries
        assign_case(
            monkeypatch,
            tmp_path,
            "review_delivery",
            "delivery-reviewer",
            delivery_id=str(delivery_id),
        )
        await claim(c, "delivery", "review")
        [item] = (await c.get("/api/admin/v1/knowbot-board/delivery")).json()["items"]
        assert item["category"] == "to_review"
        [open_one] = item["deliveries"]
        assert open_one["auto_check"]["findings"] == [
            {"kind": "outputs_missing", "case_id": "c1"}
        ]
        assert (await c.get("/api/admin/v1/knowbot-categories")).json()["categories"][
            0
        ] == "finance.securities_advisory"
        kb = app.dependency_overrides[knowbot_routes.delivery_service]().knowbase
        kb.fail = True
        assert (await c.get("/api/admin/v1/knowbot-board/delivery")).json()[
            "items"
        ] == []
        blocked = await c.post(
            f"/api/admin/v1/knowbot-deliveries/{delivery_id}/review",
            json={"approved": True},
            headers=ADMIN,
        )
        assert blocked.status_code == 404
        assert not knowmart.delivered
        kb.fail = False
        reviewed = await c.post(
            f"/api/admin/v1/knowbot-deliveries/{open_one['delivery_id']}/review",
            json={"approved": True},
            headers=ADMIN,
        )
        assert reviewed.json()["status"] == "approved", reviewed.text
        assert reviewed.json()["delivered_at"] is not None
        assert knowmart.delivered[0]["manifest"] == manifest()
        listed = await c.get("/api/web/v1/method-directory/listed-experts")
        assert listed.status_code == 404
        owner_stop = f"/api/web/v1/knowbot-experts/{expert['expert_id']}/stop"
        assert (
            await c.post(owner_stop, json={"reason": "不用了"}, headers=WEB)
        ).status_code == 404
        assert knowmart.stopped == []

        stopped = await c.post(
            f"{ebase}/stop", json={"reason": "运营停用"}, headers=ADMIN
        )
        assert stopped.json()["stage"] == "stopped"
        assert knowmart.stopped == [
            {"owner_subject": OWNER, "knowbot_id": "kb-1", "version": "1"}
        ]


@pytest.mark.asyncio
async def test_admin_sees_how_far_a_running_test_got_and_users_do_not(wired) -> None:
    """测试中看进度（待办账 135）：管理端测试上带进度，跑完就没有；用户的结果不变。"""
    svc, _, runtime, _ = wired
    request, _, test = await _testing(svc)
    progress = {
        "case_id": "c1",
        "cases_done": 0,
        "cases_total": 1,
        "step": 2,
        "steps_total": 2,
        "step_title": "回答",
        "attempt": 1,
        "spent": "0.120000",
    }
    runtime.results[test.run_id] = result(test.run_id, "running", progress=progress)
    await svc.refresh(str(test.id))
    async with client() as c:
        c.cookies.set(ADMIN_SID, "testing")
        await claim(c, "tests")
        [shown] = (await c.get("/api/admin/v1/knowbot-board/tests")).json()["items"]
        assert shown["category"] == "running"
        assert shown["test"]["progress"] == progress | {"queued_behind": None}
        assert shown["test"]["run_status"] == "running"
        c.cookies.set(WEB_SID, "member")
        mine = (await c.get(f"/api/web/v1/knowbot-requests/{request.id}")).json()
        assert "progress" not in str(mine)
        runtime.results[test.run_id] = result(test.run_id, "passed")
        await svc.refresh(str(test.id))
        assert (await c.get("/api/admin/v1/knowbot-board/tests")).json()["items"] == []
        assert (
            await c.get(f"/api/admin/v1/knowbot-tests/{test.id}/outputs")
        ).status_code == 404


@pytest.mark.asyncio
async def test_admin_sees_a_test_that_was_accepted_but_has_not_started(wired) -> None:
    """运行方受理了还没开跑：管理端拿到「已受理」、没有开跑时间（账 136 第 ②）；
    排在测试账号别的委托后面时，进度里带那件委托的编号（0034 §三.3）。"""
    svc, _, runtime, _ = wired
    _, _, test = await _testing(svc)
    runtime.results[test.run_id] = result(
        test.run_id, "accepted", blocked="computer_offline"
    )
    await svc.refresh(str(test.id))
    async with client() as c:
        c.cookies.set(ADMIN_SID, "testing")
        await claim(c, "tests")
        [shown] = (await c.get("/api/admin/v1/knowbot-board/tests")).json()["items"]
        assert shown["category"] == "queued"
        assert shown["test"]["run_status"] == "accepted"
        assert shown["test"]["run_running_since"] is None
        # 账 141：已受理没开跑时，写明在等什么
        assert shown["test"]["run_blocked"] == "computer_offline"
        behind = "03e447a0-0000-4000-8000-000000000000"
        queued = {
            "case_id": "c1",
            "cases_done": 0,
            "cases_total": 3,
            "step": 0,
            "steps_total": 8,
            "spent": "0",
            "queued_behind": behind,
        }
        runtime.results[test.run_id] = result(
            test.run_id,
            "running",
            started_at="2026-10-19T00:49:14Z",
            progress=queued,
        )
        await svc.refresh(str(test.id))
        [shown] = (await c.get("/api/admin/v1/knowbot-board/tests")).json()["items"]
        assert shown["test"]["run_running_since"].startswith("2026-10-19T00:49:14")
        assert shown["test"]["progress"]["queued_behind"] == behind
        assert shown["test"]["run_blocked"] is None


@pytest.mark.asyncio
async def test_unknown_ids_are_404(wired) -> None:
    async with client() as c:
        c.cookies.set(ADMIN_SID, "testing")
        missing = await c.post(
            "/api/admin/v1/knowbot-tests/not-a-uuid/refresh", headers=ADMIN
        )
        assert missing.status_code == 404
        assert (await c.get("/api/admin/v1/knowbot-requests/x")).status_code == 404
        c.cookies.set(ADMIN_SID, "delivery")
        gone = await c.post(
            "/api/admin/v1/knowbot-experts/not-a-uuid/return", headers=ADMIN
        )
        assert gone.status_code == 404


@pytest.mark.asyncio
async def test_the_old_data_routes_are_gone(wired) -> None:
    """decisions ⑰：knowlab 不再存用户数据（在 knowbase user-data/v2），旧的知识库
    接口没有了，详情页也不再带数据。"""
    async with client() as c:
        c.cookies.set(WEB_SID, "member")
        files = {"file": ("年报.pdf", b"%PDF-1.7 test", "application/pdf")}
        assert (await c.get("/api/web/v1/knowbot-datasets")).status_code == 404
        made = await c.post("/api/web/v1/knowbot-datasets", files=files, headers=WEB)
        assert made.status_code == 404
        request_id = (
            await wired[0].submit(
                OWNER, KnowbotRequestIn.model_validate(request_body())
            )
        ).id
        c.cookies.set(ADMIN_SID, "incubation")
        await claim(c, "acceptance")
        detail = (await c.get(f"/api/admin/v1/knowbot-requests/{request_id}")).json()
        assert "datasets" not in detail and "answered" not in detail


@pytest.mark.asyncio
async def test_questions_through_the_api(wired) -> None:
    svc, _, runtime, _ = wired
    request, draft, test = await _testing(svc)
    runtime.results[test.run_id] = waiting(test.run_id)
    await svc.refresh(str(test.id))
    async with client() as c:
        c.cookies.set(ADMIN_SID, "incubation")
        assert (await c.get("/api/admin/v1/knowbot-questions")).status_code == 403
        c.cookies.set(ADMIN_SID, "testing")
        await claim(c, "tests")
        wrong = await c.get(
            "/api/admin/v1/knowbot-questions", params={"target": str(uuid4())}
        )
        assert wrong.json()["questions"] == []
        listed = (
            await c.get(
                "/api/admin/v1/knowbot-questions", params={"target": str(test.id)}
            )
        ).json()["questions"]
        ids = {q["kind"]: q["question_id"] for q in listed}
        assert set(ids) == {"tool_approval", "ask_before", "question"}
        progress = next(item for item in listed if item["kind"] == "tool_approval")
        assert not progress["options"] and progress["owner_subject"] is None
        assert not progress["allow_free_text"] and "subject" not in progress
        assert {q["kind"]: q["route"] for q in listed} == {
            "tool_approval": None,
            "ask_before": "user",
            "question": "user",
        }
        base = "/api/admin/v1/knowbot-questions"
        take = f"{base}/{ids['ask_before']}/take"
        assert (await c.post(take, json={"reason": "x"})).status_code == 403
        assert (
            await c.post(take, json={"reason": ""}, headers=ADMIN)
        ).status_code == 422
        taken = await c.post(take, json={"reason": "跑法：取几年"}, headers=ADMIN)
        assert taken.status_code == 204
        back = await c.post(f"{base}/{ids['ask_before']}/to-user", headers=ADMIN)
        assert back.status_code == 204
        approve = await c.post(
            f"{base}/{ids['tool_approval']}/answer",
            json={"decision": "approve"},
            headers=ADMIN,
        )
        assert approve.status_code == 422
        assert (
            await c.post(
                f"{base}/{ids['tool_approval']}/answer",
                json={"text": "yes"},
                headers=ADMIN,
            )
        ).status_code == 409
        refused = await c.post(
            f"{base}/{ids['question']}/answer", json={"text": "我替他答"}, headers=ADMIN
        )
        assert refused.status_code == 409


@pytest.mark.asyncio
async def test_trial_permission_belongs_to_the_author_not_the_assigned_operator(wired):
    svc, _, runtime, _ = wired
    request, _, test = await _testing(svc)
    runtime.results[test.run_id] = waiting(test.run_id)
    await svc.refresh(str(test.id))
    url = f"/api/web/v1/knowbot-requests/{request.id}/trial-permissions"
    async with client() as c:
        c.cookies.set(ADMIN_SID, "testing")
        await claim(c, "tests")
        assert (await c.get(url)).status_code == 401
        c.cookies.set(WEB_SID, "member")
        listed = await c.get(url)
        assert (
            listed.status_code == 200 and listed.headers["cache-control"] == "no-store"
        )
        [item] = listed.json()["items"]
        assert "subject" not in item
        address = url + "/" + item["question_id"]
        current = (await c.get(address)).json()
        assert current["choices"] == ["decline", "cancel"]
        command = {
            k: current[k]
            for k in (
                "approval_kind",
                "subject_digest",
                "case_id",
                "target_state_version",
                "interaction_id",
                "run_id",
            )
        }
        command["decision"] = "decline"
        assert (await c.post(address, json=command)).status_code == 403
        for change in (
            {"owner_subject": OWNER},
            {"approval_kind": "business"},
            {"decision": "approve"},
        ):
            assert (
                await c.post(address, json=command | change, headers=WEB)
            ).status_code == 422
        assert (
            await c.post(
                address, json=command | {"interaction_id": str(uuid4())}, headers=WEB
            )
        ).status_code == 409
        receipt = await c.post(address, json=command, headers=WEB)
        assert receipt.status_code == 200 and receipt.json()["decision"] == "decline"
        assert receipt.json()["choices"] == [] and not receipt.json()["subject"]
        assert (await c.get(address)).json() == receipt.json()
        assert not runtime.answers


@pytest.mark.asyncio
async def test_outputs_through_the_api(wired) -> None:
    """测试岗仅在本次代测经办期间可查该次产出，结束后作者保留记录。"""
    svc, repo, runtime, _ = wired
    request, draft, test = await _testing(svc)
    runtime.case_outputs[(test.run_id, "c1")] = CaseOutputsV1.model_validate(
        {
            "contract": CONTRACT,
            "run_id": test.run_id,
            "case_id": "c1",
            "deliverable": {"path": "底稿/成稿.md", "text": "# 成稿"},
        }
    )
    async with client() as c:
        c.cookies.set(WEB_SID, "member")
        c.cookies.set(ADMIN_SID, "testing")
        path = f"/api/admin/v1/knowbot-tests/{test.id}/outputs"
        assert (await c.get(path)).status_code == 404
        await claim(c, "tests")
        shown = await c.get(path)
        assert shown.status_code == 200 and shown.json()["cases"] == []
        runtime.results[test.run_id] = result(test.run_id, "passed")
        await svc.refresh(str(test.id))
        [kept] = await svc.test_outputs(await repo.get_test(test.id), request)
        assert kept.case_id == "c1" and kept.outputs["deliverable"]["text"] == "# 成稿"
        admin = await c.get(path)
        assert admin.status_code == 404  # 本轮已结束，不能从旧测试取原件
        assert (await c.get("/api/admin/v1/knowbot-board/tests")).json()["items"] == []
        c.cookies.set(ADMIN_SID, "incubation")
        await claim(c, "incubation")
        doc = await c.get(f"/api/admin/v1/knowbot-drafts/{draft.id}/manifest")
        assert doc.json()["manifest"] == manifest()


@pytest.mark.asyncio
async def test_operators_see_only_the_platform_steps(wired) -> None:
    """运营只看得到平台模式的那几步（SDD 0046 第四节）：自助的准专家、自助测试、它的
    报告与问题，管理端的栏、数、详情页都不列，按编号来是 404；作者自己照常看得到、
    答得了。"""
    svc, repo, runtime, _ = wired
    request = await accepted_request(svc)
    mine = await repo.create_draft(
        request_id=request.id,
        request_version=1,
        revision=1,
        version="1",
        manifest=manifest(),
        mode="self",
    )
    await repo.update_draft(mine.id, rules_reviewed_by="program")
    ours = await platform_draft(svc, str(request.id), manifest())  # 平台孵化的，第 2 稿
    test = await svc.start_self_test(
        OWNER,
        str(mine.id),
        environment_id=COMPUTER,
        workspace_root=COMPUTER_ROOT,
        budget_limit="5",
        timeout_seconds=600,
    )
    runtime.results[test.run_id] = waiting(test.run_id)
    await svc.refresh(str(test.id))
    # 自助测的问题都归作者本人，连工具审批（它的 route 照旧为空，看测试的模式）
    assert {(q.kind, q.route) for q in repo.questions.values()} == {
        ("tool_approval", None),
        ("ask_before", "user"),
        ("question", "user"),
    }
    approval = next(q for q in repo.questions.values() if q.kind == "tool_approval")
    async with client() as c:
        c.cookies.set(ADMIN_SID, "incubation")
        await claim(c, "incubation")
        detail = (await c.get(f"/api/admin/v1/knowbot-requests/{request.id}")).json()
        assert [d["draft_id"] for d in detail["drafts"]] == [str(ours.id)]
        assert detail["tests"] == [] and "answered" not in detail
        assert detail["summary"]["test"] is None
        assert str(mine.id) not in str(detail["timeline"])
        assert str(test.id) not in str(detail["timeline"])
        for column, job in (("tests", "testing"), ("incubation", "incubation")):
            c.cookies.set(ADMIN_SID, job)
            items = (await c.get(f"/api/admin/v1/knowbot-board/{column}")).json()[
                "items"
            ]
            assert str(mine.id) not in str(items) and str(test.id) not in str(items)
        c.cookies.set(ADMIN_SID, "testing")
        assert (await c.get("/api/admin/v1/knowbot-questions")).json()[
            "questions"
        ] == []
        drafts, tests = "/api/admin/v1/knowbot-drafts", "/api/admin/v1/knowbot-tests"
        questions = "/api/admin/v1/knowbot-questions"
        for method, path, body in (
            ("GET", f"{drafts}/{mine.id}/manifest", None),
            ("POST", f"{drafts}/{mine.id}/rules-review", None),
            ("POST", f"{drafts}/{mine.id}/review-request", None),
            ("POST", f"{drafts}/{mine.id}/test", {"timeout_seconds": 600}),
            ("POST", f"{tests}/{test.id}/refresh", None),
            ("POST", f"{tests}/{test.id}/reset", None),
            ("GET", f"{tests}/{test.id}/outputs", None),
            ("POST", f"{questions}/{approval.id}/answer", {"decision": "approve"}),
            ("POST", f"{questions}/{approval.id}/to-user", None),
        ):
            job = "incubation"
            if path.startswith((tests, questions)) or path.endswith("/test"):
                job = "testing"
            if path.endswith("/rules-review"):
                job = "delivery"
            c.cookies.set(ADMIN_SID, job)
            got = await c.request(method, path, json=body, headers=ADMIN)
            assert got.status_code == 404, (path, got.text)
        # 平台孵化的那一稿照常看得到
        c.cookies.set(ADMIN_SID, "incubation")
        assert (await c.get(f"{drafts}/{ours.id}/manifest")).status_code == 200
