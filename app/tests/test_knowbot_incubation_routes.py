"""AI 孵化一轮的接口（web端，作者本人）：会话与 CSRF、不是自己的 404、发起（默认上限与
上次的电脑）、一轮在跑 409、刷新存交回、建议三种处理与出处核不上、缺口进审核栏、导入
skill 当种子；管理端看不到缺口。"""

from __future__ import annotations

from typing import Any, cast

import pytest

import app.interfaces.http.middleware.auth as auth_middleware
from app.application.ports.knowbots import KnowlabRepository, RuntimeTestClient
from app.application.services.knowbot_board import KnowbotBoard
from app.application.services.knowbot_incubation import KnowbotIncubationService
from app.application.services.knowbot_proposals import KnowbotProposalService
from app.application.services.knowbot_questions import KnowbotQuestionService
from app.application.services.knowbot_service import KnowbotCreationService
from app.application.services.knowbot_workdraft import KnowbotWorkdraftService
from app.domain.classification import Filter
from app.domain.knowbots.drafts import KnowbotRequestIn
from app.domain.knowbots.incubation import IncubationResultV1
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
from tests.test_knowbot_workdraft_routes import ADMIN_SID, WEB, WEB_SID, client

HANDBACK: dict[str, Any] = {
    "sources": [
        {"path": "scope/does", "kind": "idea", "quote": "按我的口径分析一家公司"},
        {"path": "tagline", "kind": "idea", "quote": "创意里没有这句"},
    ],
    "gaps": [{"id": "g1", "question": "毛利率按哪个口径？", "proposal": "合并口径"}],
    "suggestions": [
        {
            "id": "s1",
            "path": "scope/does",
            "op": "set",
            "value": "分析一家公司",
            "reason": "创意里写了",
        },
        {
            "id": "s2",
            "path": "tagline",
            "op": "set",
            "value": "我的方法",
            "reason": "一句话介绍",
        },
    ],
}


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch):
    from tests.test_formal_method_service import Repository

    fake, incubator = Repository(), FakeIncubator()
    own_computer(fake)
    # Only this fixture bridges the partial doubles. Calls outside the
    # incubation scenario must still fail on the absent method.
    repo = cast(KnowlabRepository, fake)
    runtime = cast(RuntimeTestClient, FakeRuntime())
    svc = KnowbotCreationService(repo, runtime)
    web = FakeAuthService({"member": session("web", "profile:read")})
    admin = FakeAuthService(
        {"admin": session("admin", "knowlab:admin", "knowlab:release")}
    )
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
    app.dependency_overrides[knowbot_routes.question_service] = lambda: (
        KnowbotQuestionService(repo, runtime)
    )
    try:
        yield svc, fake, incubator
    finally:
        app.dependency_overrides.clear()


async def _mine(svc: KnowbotCreationService, owner: str = OWNER):
    return await svc.submit(owner, KnowbotRequestIn.model_validate(request_body()))


@pytest.mark.asyncio
async def test_rounds_need_my_session_csrf_and_my_name(wired) -> None:
    svc, _, incubator = wired
    mine, theirs = await _mine(svc), await _mine(svc, "someone-else")
    base = f"/api/web/v1/knowbot-requests/{mine.id}/workdraft/incubations"
    async with client() as c:
        assert (await c.get(base)).status_code == 401
        c.cookies.set(ADMIN_SID, "admin")
        assert (await c.post(base, json={"action": "draft"})).status_code == 401
        c.cookies.set(WEB_SID, "member")
        assert (await c.post(base, json={"action": "draft"})).status_code == 403
        other = f"/api/web/v1/knowbot-requests/{theirs.id}/workdraft/incubations"
        assert (await c.get(other)).status_code == 404
        refused = await c.post(other, json={"action": "draft"}, headers=WEB)
        assert refused.status_code == 404
        assert (
            await c.post(
                base,
                json={
                    "action": "draft",
                    "selection_revision": 1,
                    "budget_limit": "0.75",
                },
                headers=WEB,
            )
        ).status_code == 404
    assert incubator.started == []


@pytest.mark.asyncio
async def test_method_directory_uses_logged_in_owner_before_and_during_incubation(
    wired, monkeypatch
):
    from unittest.mock import AsyncMock

    from app.application.services.formal_methods import FormalMethodService

    svc, repo, _ = wired
    from app.application.services.method_drafts import (
        CreateMethodDraftIn,
        MethodDraftService,
    )

    request = await _mine(svc)
    foreign = await _mine(svc, "another-owner")
    drafts = MethodDraftService(repo)
    tool = CreateMethodDraftIn(title="First", method_kind="tool")
    own = await drafts.create(OWNER, tool)
    other = await drafts.create("another-owner", tool)
    expert = await drafts.create(OWNER, CreateMethodDraftIn(title="Expert"))
    resources = "/api/web/v1/method-drafts/{method_id}/resources"
    url = resources.format(**own)
    query = {
        "revision": own["revision"],
        "classification": {"revision": 3, "choices": [{"services": ["ind_0021"]}]},
    }
    sources = AsyncMock(return_value={"items": []})
    tools = AsyncMock(return_value={"items": [], "next": None})
    monkeypatch.setattr(svc.runtimes, "formal_method_sources", sources, raising=False)
    monkeypatch.setattr(svc.runtimes, "incubation_tool_versions", tools, raising=False)
    app.dependency_overrides[knowbot_routes.formal_service] = lambda: (
        FormalMethodService(repo, svc.runtimes)
    )
    async with client() as c:
        home = "/api/web/v1/method-directory"
        assert (await c.post(url, headers=WEB, json=query)).status_code == 401
        c.cookies.set(WEB_SID, "member")
        draft = f"/api/web/v1/knowbot-requests/{request.id}"
        legacy = url + "?revision=" + str(own["revision"])
        assert (await c.get(legacy)).status_code == 405
        assert (await c.post(legacy, headers=WEB, json=query)).status_code == 400
        assert (await c.post(url, json=query)).status_code == 403
        research = {
            **query,
            "classification": dict(revision=3, choices=[dict(industry="ind_0021")]),
        }
        assert (await c.post(url, headers=WEB, json=research)).status_code == 400
        assert (await c.get(home + "/sources")).status_code == 404
        assert (await c.get(draft + "/formal-method-sources")).status_code == 404
        for kind in ("script", "instruction"):
            rejected = await c.put(
                f"{home}/sources/{request.id}/versions/1",
                headers=WEB,
                json={"kind": kind, "name": "old", "content": "retired"},
            )
            assert rejected.status_code == 404
        for row in (other, expert):
            assert (
                await c.post(
                    resources.format(**row),
                    headers=WEB,
                    json={**query, "revision": row["revision"]},
                )
            ).status_code == 404
        stale = {**own, "revision": own["revision"] + 1}
        assert (
            await c.post(
                url, headers=WEB, json={**query, "revision": stale["revision"]}
            )
        ).status_code == 409
        sources.assert_not_awaited()
        assert (await c.post(url, headers=WEB, json=query)).status_code == 200
        sources.assert_awaited_once_with(
            "knowbench", OWNER, Filter.model_validate(query["classification"])
        )

        async def retire_during_lookup(*args):
            await drafts.delete(OWNER, own["method_id"], own["revision"])
            return {"items": []}

        sources.side_effect = retire_during_lookup
        assert (await c.post(url, headers=WEB, json=query)).status_code == 404
        for url in (home + "/shared-tools", draft + "/incubation-tools"):
            assert (await c.get(url)).status_code == 200
            tools.assert_awaited_with(
                "knowbench", OWNER, reference=None, after=None, declaration=None
            )
        tools.reset_mock()
        retired = f"{draft}/incubation-tools/{request.id}/versions/1"
        assert (
            await c.get(retired, params={"digest": "sha256:" + "a" * 64})
        ).status_code == 404
        tools.assert_not_awaited()
        browse = AsyncMock(
            return_value={"items": [], "categories": [], "total": 0, "next": None}
        )
        monkeypatch.setattr(svc.runtimes, "browse_directory", browse, raising=False)
        url = home + "/browse/owned?kind=tool&category=data.lookup&request_id="
        assert (await c.get(url + str(foreign.id))).status_code == 404
        browse.assert_not_awaited()
        assert (await c.get(url + str(request.id))).status_code == 200
        browse.assert_awaited_once_with(
            "knowbench",
            OWNER,
            "owned",
            {"kind": "tool", "offset": 0, "category": "data.lookup"},
        )
        assert sources.await_count == 2


@pytest.mark.asyncio
async def test_binding_checks_the_exact_center_version_and_only_the_edited_field(
    wired, monkeypatch
):
    from unittest.mock import AsyncMock

    from app.application.services.formal_methods import FormalMethodService
    from app.application.services.method_drafts import (
        MethodDraftService,
    )
    from tests.test_tool_variants_and_source_policy import _standardize_script_doc

    svc, repo, _ = wired
    methods = FormalMethodService(repo, svc.runtimes)
    drafts = MethodDraftService(repo)
    app.dependency_overrides[knowbot_routes.formal_service] = lambda: methods
    app.dependency_overrides[knowbot_routes.draft_v2_service] = lambda: drafts
    lookup = AsyncMock()
    monkeypatch.setattr(svc.runtimes, "formal_method_sources", lookup, raising=False)
    doc, source = _standardize_script_doc()
    procedure = doc["procedure"]
    from app.domain.knowbots.managed_capabilities_generated import ProgramInterface

    def fields(ports):
        return {
            "type": "object",
            "properties": {name: spec["schema"] for name, spec in ports.items()},
            "required": [name for name, spec in ports.items() if spec["required"]],
            "additionalProperties": False,
        }

    program = ProgramInterface.model_validate(
        {
            "source_id": source["source"],
            "version": 1,
            "digest": source["digest"],
            "entry": source["entry"],
            "kind": "script_file",
            "python": "3.13",
            "dependencies": [],
            "contract_digest": "sha256:" + "a" * 64,
            "name": "财报原文",
            "caller_limit": None,
            "program_access": dict(
                requirement_id="program-execute",
                capability_ref="isolated-script",
                version="1",
                operations=["execute"],
                resources=[],
                data_transfer=dict(
                    destination="https://sandbox.example.test",
                    argument_fields=["text"],
                    purpose="标准化",
                ),
            ),
            "purpose": "标准化",
            "input_schema": fields(procedure["inputs"]),
            "output_schema": fields(procedure["outputs"]),
        }
    )
    inspected = AsyncMock(return_value=program)
    monkeypatch.setattr(svc.runtimes, "program_interface", inspected, raising=False)
    base = "/api/web/v1/method-drafts"
    body = {"method_kind": "tool", "title": "Test procedure"}
    async with client() as c:
        c.cookies.set(WEB_SID, "member")
        assert (
            await c.post(base, headers=WEB, json={**body, "source": source})
        ).status_code == 422
        original = (await c.post(base, headers=WEB, json=body)).json()
        url = f"{base}/{original['method_id']}"
        resources = f"{url}/resources/programs/{program.source_id}/1"
        params = {
            "revision": original["revision"],
            "digest": program.digest,
            "entry": program.entry,
        }
        invalid = {**params, "revision": original["revision"] + 1}
        assert (await c.get(resources, params=invalid)).status_code == 409
        inspected.assert_not_awaited()
        response = await c.get(resources, params=params)
        assert response.status_code == 200, response.text
        info = response.json()
        assert info["suggested"]["inputs"]["text"]["schema"] == {"type": "string"}
        assert (
            info["suggested"]["outputs"]["rows"]["schema"]
            == (procedure["outputs"]["rows"]["schema"])
        )
        inspected.assert_awaited_once_with(
            "knowbench", OWNER, program.source_id, 1, program.digest, program.entry
        )
        edit = {
            "revision": original["revision"],
            "elements": {"procedure": procedure},
            "confirm_paths": ["element:procedure"],
        }

        async def save(**changes):
            return await c.patch(url, headers=WEB, json={**edit, **changes})

        assert (await save(source=source)).status_code == 422
        assert (await save(confirm_paths=["capability.purpose"])).status_code == 400
        assert (
            await save(elements={"title": "unrelated", "procedure": procedure})
        ).status_code == 400
        lookup.assert_not_awaited()
        for items in (
            [],
            [{**source, "version": "2"}],
            [{**source, "digest": "sha256:" + "3" * 64}],
            [source, source],
        ):
            lookup.return_value = {"items": items}
            assert (await save()).status_code == 409
        lookup.return_value = {"items": [source]}
        assert (await save(installation=[source["source"], 1])).status_code == 409
        assert (await save()).status_code == 409
        edit["program_contract_digest"] = info["contract_digest"]
        assert (await save()).status_code == 409
        access = info["program_access"]
        edit["program_access"] = access
        procedure["implementation"]["requirement_ids"] = [access["requirement_id"]]
        transfer = {
            **access["data_transfer"],
            "destination": "https://other.example.test",
        }
        assert (
            await save(program_access={**access, "data_transfer": transfer})
        ).status_code == 409
        inspected.return_value = program.model_copy(update={"program_access": None})
        assert (await save()).status_code == 409
        inspected.return_value = program.model_copy(update={"caller_limit": "codex"})
        wrong_caller = await save()
        assert (
            wrong_caller.status_code == 400
            and wrong_caller.json()["code"] == "program_interface_mismatch"
        )
        assert (await c.get(url)).json()["source"] is None
        inspected.return_value = program
        for change in [
            {"inputs": {"query": procedure["inputs"]["text"]}},
            {"outputs": {}},
            {"inputs": {"text": {**procedure["inputs"]["text"], "required": False}}},
            {
                "inputs": {
                    "text": {
                        **procedure["inputs"]["text"],
                        "schema": {"type": "integer"},
                    }
                }
            },
        ]:
            result = await save(elements={"procedure": {**procedure, **change}})
            assert result.status_code == 400, result.text
            assert result.json()["code"] == "program_interface_mismatch"
        inspected.return_value = program.model_copy(
            update={"contract_digest": "sha256:" + "b" * 64}
        )
        assert (await save()).status_code == 409
        assert (await c.get(url)).json()["source"] is None
        inspected.return_value = program
        bound = await save()
        assert bound.status_code == 200, bound.text
        updated = bound.json()
        assert updated["revision"] == original["revision"] + 1
        assert updated["source"] == source
        assert updated["draft_contract"]["access_ceiling"] == [access]
        assert (
            await save(
                revision=updated["revision"],
                elements={"access_ceiling": []},
                confirm_paths=[],
                program_contract_digest=None,
                program_access=None,
            )
        ).status_code == 400
        assert (
            updated["draft_contract"]["unconfirmed_paths"]
            == original["draft_contract"]["unconfirmed_paths"]
        )
        lookup.reset_mock()
        assert (await save()).status_code == 409
        lookup.assert_not_awaited()
        assert (await c.get(url)).json()["source"] == source
        assert (await c.get(resources, params=params)).status_code == 409
        fresh = await c.get(
            resources, params={**params, "revision": updated["revision"]}
        )
        assert fresh.json()["suggested"]["outputs"] == procedure["outputs"]


@pytest.mark.asyncio
async def test_author_reviews_selection_before_saving_and_source_is_rechecked(
    wired, monkeypatch
):
    from unittest.mock import AsyncMock
    from uuid import uuid4

    svc, repo, incubator = wired
    request = await _mine(svc)
    from app.application.services.method_drafts import HandoffSeedIn, MethodDraftService
    from app.domain.knowbots.formal_method import MethodDraftV2

    mid = uuid4()
    await MethodDraftService(repo).create_from_handoff(
        OWNER,
        HandoffSeedIn(
            title="核对",
            goal="核对",
            draft_contract=MethodDraftV2(
                title="核对",
                purpose="核对",
                method_kind="tool",
                applies_when=("年度数据齐全",),
                excludes=("季度预测",),
            ),
        ),
        method_id=mid,
        request_id=request.id,
    )
    source = dict(
        asset_id=str(uuid4()),
        asset_revision=3,
        kind="skill_instruction",
        source=str(uuid4()),
        entry="核对四行",
        version="1",
        digest="sha256:" + "a" * 64,
        license_basis="author_owned",
    )
    retired = dict(
        source, asset_id=None, asset_revision=None, kind="registered_instruction"
    )
    sources = AsyncMock(return_value={"items": [retired, source]})
    for name, fn in {
        "method_skill_center_incubation_methods": AsyncMock(return_value=[]),
        "incubation_tool_versions": AsyncMock(return_value={"items": [], "next": None}),
        "formal_method_sources": sources,
        "planning_capabilities": AsyncMock(
            return_value={"patterns": {"sequence": True}}
        ),
    }.items():
        monkeypatch.setattr(svc.runtimes, name, fn, raising=False)
    base = f"/api/web/v1/knowbot-requests/{request.id}/workdraft"
    async with client() as c:
        c.cookies.set(WEB_SID, "member")
        missing = await c.post(
            base + "/incubations",
            json={"action": "draft", "selection_revision": 1},
            headers=WEB,
        )
        assert missing.status_code == 422
        assert not repo.incubations
        r = await c.post(
            base + "/incubations",
            json={"action": "draft", "selection_revision": 1, "budget_limit": "0.75"},
            headers=WEB,
        )
        assert r.status_code == 201, r.text
        view = r.json()["incubation"]
        url = base + "/incubations/" + view["incubation_id"]
        record = next(iter(repo.incubations.values()))
        assert record.budget_limit == "0.75"
        assert list(record.seed["selection_context"]["instructions"]) == ["i1"]
        assert (
            record.seed["selection_context"]["instructions"]["i1"]["asset_revision"]
            == 3
        )
        assert (
            record.seed["selection_context"]["instructions"]["i1"]["digest"]
            == source["digest"]
        )
        selection = dict(
            status="ready",
            reason="已获权的核对指令足够",
            steps=[dict(id="check", task="核对数据", method="i1")],
            patterns=[],
            routing_required=False,
        )
        incubator.results[record.run_id] = IncubationResultV1.model_validate(
            dict(
                contract="knowbot-incubation/v1",
                incubation_id=record.run_id,
                status="succeeded",
                cost={"spent": "0.12"},
                handback={"selection": selection},
            )
        )
        refresh = await c.post(url + "/refresh", headers=WEB)
        assert refresh.json()["incubation"]["selection"]["status"] == "ready"
        assert (await MethodDraftService(repo).get(OWNER, str(mid)))[
            "formal_method"
        ] is None
        command = dict(
            revision=1,
            method_id=str(mid),
            cases={},
            template=dict(
                template="checked_delivery/v1",
                goal="核对",
                deliverable="四行小计",
                check="逐行一致",
                evidence="原表",
            ),
            step_text={"check": "逐行核对后留依据"},
            confirmed=True,
        )
        assert (
            await c.post(
                url + "/confirm-selection",
                headers=WEB,
                json={**command, "confirmed": False},
            )
        ).status_code in (400, 422)
        sources.return_value = {"items": [retired]}
        assert (
            await c.post(url + "/confirm-selection", headers=WEB, json=command)
        ).status_code == 404
        sources.return_value = {"items": [source]}
        saved = await c.post(url + "/confirm-selection", headers=WEB, json=command)
        assert saved.status_code == 200, saved.text
        result = saved.json()
        detail = await MethodDraftService(repo).get(OWNER, str(mid))
        assert detail["draft_contract"]["applies_when"] == ["年度数据齐全"]
        assert detail["draft_contract"]["excludes"] == ["季度预测"]
        assert detail["source"] == source
        assert detail["draft_contract"]["procedure"]["instructions"].startswith(
            "逐行核对后留依据"
        )
        assert detail["formal_method"] is None
        replay = await c.post(url + "/confirm-selection", headers=WEB, json=command)
        assert replay.json()["revision"] == result["revision"]
        assert (
            await c.post(
                url + "/confirm-selection",
                headers=WEB,
                json={**command, "step_text": {"check": "覆盖"}},
            )
        ).status_code == 409


@pytest.mark.asyncio
async def test_archived_workdraft_cannot_invoke_retired_manual_tools(wired):
    request = await _mine(wired[0])
    async with client() as c:
        c.cookies.set(WEB_SID, "member")
        vocab = await c.get("/api/web/v1/slot-vocabulary")
        assert vocab.status_code == 200 and all(
            isinstance(domain["label"], str) for domain in vocab.json()["domains"]
        )
        base = f"/api/web/v1/knowbot-requests/{request.id}"
        for path in (
            "workdraft/column-check",
            "workdraft/candidate-preview",
            "incubation-tools/matching-outputs",
            "incubation-tools/scan-outputs",
        ):
            assert (
                await c.post(f"{base}/{path}", json={}, headers=WEB)
            ).status_code == 404


def test_author_receives_the_same_selection_shape_that_was_reviewed():
    from datetime import UTC, datetime
    from uuid import uuid4

    from jsonschema import Draft202012Validator

    from app.application.ports.knowbots import IncubationRecord
    from app.domain.knowbots.selection import Selection
    from app.interfaces.endpoints.knowbot_views import incubation_view

    proposal = Selection.model_validate(
        {
            "status": "clarify",
            "reason": "Which period?",
            "steps": [],
            "routing_required": False,
        }
    ).model_dump(mode="json")
    validator = Draft202012Validator(Selection.model_json_schema())
    validator.validate(proposal)
    record = IncubationRecord(
        id=uuid4(),
        request_id=uuid4(),
        workdraft_id=uuid4(),
        owner_subject="author",
        round=1,
        action="draft",
        status="succeeded",
        run_id="example",
        budget_limit="1",
        timeout_seconds=60,
        environment_id="computer",
        workspace_root="/workspace",
        request_version=1,
        started_at=datetime.now(UTC),
        seed={"selection_context": {"partial": False, "methods": {}, "patterns": {}}},
        handback={"selection": proposal},
    )
    validator.validate(incubation_view(record, [])["selection"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "location", ["cloud_browser", "local_browser", "local_desktop"]
)
async def test_lookup_rechecks_the_selected_target_without_an_author_account(
    wired, monkeypatch, location
):
    from unittest.mock import AsyncMock

    from app.application.services.formal_methods import FormalMethodService
    from app.application.services.method_drafts import MethodDraftService
    from tests.test_tool_variants_and_source_policy import _standardize_script_doc

    svc, repo, _ = wired
    methods = FormalMethodService(repo, svc.runtimes)
    drafts = MethodDraftService(repo)
    app.dependency_overrides[knowbot_routes.formal_service] = lambda: methods
    app.dependency_overrides[knowbot_routes.draft_v2_service] = lambda: drafts
    browser = dict(
        location="cloud_browser",
        action="read_once",
        result_path="/results",
        parameter="order",
        input_label="Order",
        submit_label="Find",
        result_heading="Order ",
        result_label="Date",
        sends="order",
        returns="received",
        format="date",
    )
    identity: dict[str, object] = dict(
        kind="mcp",
        source="https://orders.example.test/orders",
        entry="lookup",
        version="2",
        digest="sha256:" + "d" * 64,
    )
    field = "browser"
    change = {"result_path": "/changed"}
    if location != "cloud_browser":
        field = "local"
        del browser["parameter"], browser["result_path"]
        browser.update(
            location=location, echo_label="Reference", policy_digest="2" * 64
        )
        if location == "local_browser":
            browser.update(site="https://orders.example.test/tracking")
            change = {"site": "https://other.example.test/tracking"}
        else:
            browser.update(image="Delivery.exe", version="1.2.3")
            change = {"version": "1.2.4"}
    identity[field] = browser
    row = dict(**identity, asset_id=None, asset_revision=None, license_basis="reviewed")
    from app.domain.knowbots.formal_method_admission import OperationInterface

    lookup = AsyncMock(return_value={"items": [row]})
    monkeypatch.setattr(svc.runtimes, "formal_method_sources", lookup, raising=False)
    operation = OperationInterface.model_validate(
        dict(
            source=row,
            input_schema={
                "type": "object",
                "properties": {"order": {"type": "string"}},
                "required": ["order"],
            },
            output_schema={
                "type": "object",
                "properties": {
                    "order": {"type": "string"},
                    "received": {"type": "string"},
                },
                "required": ["order", "received"],
            },
            callers=["host"],
        )
    )
    ref = operation.source.fingerprint()
    describe = AsyncMock(return_value=operation)
    monkeypatch.setattr(svc.runtimes, "operation_interface", describe, raising=False)
    doc, _ = _standardize_script_doc()
    procedure = dict(
        doc["procedure"], implementation=dict(**identity, requirement_ids=[])
    )
    base = "/api/web/v1/method-drafts"
    async with client() as c:
        c.cookies.set(WEB_SID, "member")
        original = (
            await c.post(
                base,
                headers=WEB,
                json={"method_kind": "tool", "title": "Check the delivery date"},
            )
        ).json()
        url = f"{base}/{original['method_id']}"

        preview_url = (
            f"{url}/resources/operations/{ref}?revision={original['revision']}"
        )
        preview = (await c.get(preview_url)).json()
        assert preview["source"] == row
        describe.assert_awaited_once_with("knowbench", OWNER, ref)
        assert preview["suggested"]["outputs"]["received"]["description"] == "Date"
        describe.return_value = operation.model_copy(update={"output_schema": None})
        assert (await c.get(preview_url)).json()["suggested"] is None
        describe.return_value = operation

        async def save(impl, **kwargs):
            return await c.patch(
                url,
                headers=WEB,
                json={
                    "elements": {"procedure": dict(procedure, implementation=impl)},
                    "operation_reference": ref,
                    "revision": original["revision"],
                    "confirm_paths": ["element:procedure"],
                    **kwargs,
                },
            )

        current = procedure["implementation"]
        assert (
            await save({k: v for k, v in current.items() if k != field})
        ).status_code == 409
        assert (
            await save(dict(current, **{field: dict(browser, **change)}))
        ).status_code == 409
        assert (
            await save(dict(current, **{field: dict(browser, cookie="forbidden")}))
        ).status_code == 400
        assert (
            await save(current, installation=[original["method_id"], 1])
        ).status_code == 409
        lookup.return_value = {"items": [dict(row, license_basis="pending")]}
        assert (await save(current)).status_code == 409
        lookup.return_value = {"items": [row]}
        assert (await save(current, operation_reference=None)).status_code == 409
        assert (
            await save(current, operation_reference="sha256:" + "a" * 64)
        ).status_code == 409
        assert (await save(current)).status_code == 400
        procedure.update(preview["suggested"])
        saved = await save(current)
        assert saved.status_code == 200, saved.text
        assert (await c.get(preview_url)).status_code == 409
        assert saved.json()["source"] == row
        assert saved.json()["revision"] == original["revision"] + 1
        assert (await c.get(url, headers=WEB)).json()["source"] == row
