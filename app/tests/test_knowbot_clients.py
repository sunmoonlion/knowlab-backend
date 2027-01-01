"""出站客户端：运行方登记、令牌缓存、错误映射、契约核对（假 Casdoor 与假目标）。"""

from __future__ import annotations

import json

import httpx
import pytest

from app.application.errors.exceptions import (
    BadGatewayError,
    BadRequestError,
    ServiceUnavailableError,
)
from app.domain.classification import Filter
from app.domain.knowbots.test_run import CONTRACT, RunRequestV1, TrialPermissionDecision
from app.infrastructure.external.knowbot_clients import (
    KnowbenchIncubationClient,
    KnowmartDeliveryClient,
    RuntimeTestClients,
    registered_runtimes,
)
from app.infrastructure.external.service_client import service_relation
from tests.knowbot_fakes import manifest, request_body, result


def relation_env(target: str, relation: str, url: str) -> dict[str, str]:
    p = f"{target.upper()}_{relation.upper()}_SERVICE_"
    return {
        f"{target.upper()}_INTERNAL_URL": url,
        p + "CLIENT_ID": f"{target}-{relation}-client",
        p + "CLIENT_SECRET": "not-a-real-secret",
        p + "SCOPE": f"{target}:{relation}",
        p
        + "DISCOVERY_URL": "https://casdoor.example.test/.well-known/openid-configuration",
        p + "BACKCHANNEL_ENDPOINT": "https://casdoor-internal.example.test",
    }


KNOWBENCH = relation_env(
    "knowbench",
    "testrun",
    "https://knowbench-tls.ns.svc.cluster.local/api/internal/v1/knowbot-runtime",
)
KNOWMART = relation_env(
    "knowmart",
    "deliver",
    "https://knowmart-tls.ns.svc.cluster.local/api/internal/v1/knowmart",
)


class FakeOidc:
    def __init__(self) -> None:
        self.calls: list[dict[str, str]] = []

    async def exchange_client_credentials(self, **kw: str) -> dict:
        self.calls.append(kw)
        return {"access_token": f"token-{len(self.calls)}", "expires_in": 300}


def run_request() -> RunRequestV1:
    return RunRequestV1.model_validate(
        {
            "contract": CONTRACT,
            "run_id": "knowlab-run-0001",
            "owner_subject": "user-123",
            "manifest": manifest(),
            "cases": request_body()["cases"],
            "budget": {"limit": "20"},
            "timeout_seconds": 600,
            "runner": {
                "kind": "user",
                "environment_id": "11111111-1111-4111-8111-111111111111",
                "workspace_root": "/home/me/work",
            },
        }
    )


def test_only_fully_configured_https_relations_count() -> None:
    assert registered_runtimes(KNOWBENCH) == frozenset({"knowbench"})
    assert registered_runtimes({}) == frozenset()
    partial = dict(KNOWBENCH)
    partial.pop("KNOWBENCH_TESTRUN_SERVICE_CLIENT_SECRET")
    assert registered_runtimes(partial) == frozenset()
    wrong_scope = KNOWBENCH | {"KNOWBENCH_TESTRUN_SERVICE_SCOPE": "knowbench:x"}
    assert registered_runtimes(wrong_scope) == frozenset()
    plain = KNOWBENCH | {"KNOWBENCH_INTERNAL_URL": "http://knowbench/api"}
    assert service_relation("knowbench", "testrun", plain) is None


@pytest.mark.asyncio
async def test_program_recommendation_is_unique_presentation_only():
    source = {
        "kind": "registered_script",
        "asset_id": None,
        "asset_revision": None,
        "source": "7346afa9-7309-4b5a-9617-8492db589bf0",
        "version": "1",
        "digest": "sha256:" + "f" * 64,
        "entry": "run.py",
        "license_basis": "owner",
    }
    label = {
        "title": "订单核验",
        "purpose": "核对出库记录",
        "category": "",
        "recommended": True,
    }
    data: dict[str, list[dict | None]] = {
        "items": [source, {**source, "version": "2"}],
        "labels": [label, {**label, "recommended": False}],
    }
    client = RuntimeTestClients(
        KNOWBENCH,
        oidc_client=FakeOidc(),
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={**data, "specialty_matches": None})
        ),
    )
    result = await client.formal_method_sources("knowbench", "author", None)
    assert result["labels"] == data["labels"]
    assert "recommended" not in result["items"][0]
    data["items"] = [{**source, "entry": "cli"}, {**source, "entry": "function:run"}]
    data["labels"] = [label, label]
    assert (await client.formal_method_sources("knowbench", "author", None))[
        "labels"
    ] == [
        label,
        label,
    ]
    for collision in (
        {**source, "entry": "cli"},
        {**source, "digest": "sha256:" + "d" * 64},
        {**source, "version": "2"},
    ):
        data["items"][1] = collision
        with pytest.raises(BadGatewayError):
            await client.formal_method_sources("knowbench", "author", None)
    data["items"][1] = {**source, "entry": "function:run"}
    data["labels"][1] = {**label, "recommended": False}
    with pytest.raises(BadGatewayError):
        await client.formal_method_sources("knowbench", "author", None)
    data["items"][1] = {**source, "version": "2"}
    for invalid in (None, label, {**label, "recommended": 0}):
        data["labels"][1] = invalid
        with pytest.raises(BadGatewayError):
            await client.formal_method_sources("knowbench", "author", None)


@pytest.mark.asyncio
async def test_installed_skill_title_is_display_only():
    asset = "7346afa9-7309-4b5a-9617-8492db589bf0"
    item = dict(
        kind="skill_instruction",
        source=f"skill:{asset}",
        version="2",
        asset_id=asset,
        asset_revision=4,
        digest="sha256:" + "f" * 64,
        entry="SKILL.md",
        license_basis="pending",
    )
    label = dict(title="核对签收", purpose="标出冲突", category="")
    data: dict[str, list] = {"items": [item], "labels": [label]}
    client = RuntimeTestClients(
        KNOWBENCH,
        oidc_client=FakeOidc(),
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={**data, "specialty_matches": None})
        ),
    )
    criterion = Filter.model_validate(
        dict(revision=3, choices=[dict(services=["ind_0021"])])
    )
    match: object = {"0": {"paths": ["服务行业"], "suggestions": ["银行 / 授信评估"]}}

    def reply(request: httpx.Request):
        assert request.method == "POST" and request.url.path.endswith(
            "/users/author/formal-method-sources"
        )
        assert json.loads(request.content) == {
            "classification": criterion.model_dump(mode="json")
        }
        return httpx.Response(200, json={**data, "specialty_matches": match})

    filtered = RuntimeTestClients(
        KNOWBENCH, oidc_client=FakeOidc(), transport=httpx.MockTransport(reply)
    )
    assert (await filtered.formal_method_sources("knowbench", "author", criterion))[
        "specialty_matches"
    ] == match
    for invalid_matches in (
        None,
        {"0": ["服务行业"]},
        {"0": {"paths": ["服务行业"]}},
        {"0": {"suggestions": ["服务行业"]}},
        {"01": {"paths": [], "suggestions": []}},
        {"1": {"paths": [], "suggestions": []}},
        {"0": {"paths": [0], "suggestions": []}},
        {"0": {"paths": [], "suggestions": ["   "]}},
        {"0": {"paths": ["重复"], "suggestions": ["重复"]}},
        {"0": {"paths": [], "suggestions": [], "account": "hidden"}},
    ):
        match = invalid_matches
        with pytest.raises(BadGatewayError):
            await filtered.formal_method_sources("knowbench", "author", criterion)
    result = await client.formal_method_sources("knowbench", "author", None)
    assert result["labels"] == [label] and "title" not in result["items"][0]
    for bad in (None, {**label, "content": "private"}, {**label, "recommended": True}):
        data["labels"][0] = bad
        with pytest.raises(BadGatewayError):
            await client.formal_method_sources("knowbench", "author", None)


@pytest.mark.asyncio
async def test_author_catalog_uses_method_skill_center_with_pagination():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and json.loads(request.content) == {
            "declaration": None
        }
        assert request.url.path.endswith(
            "/users/author/method-skill-center/incubation-methods"
        )
        assert dict(request.url.params) == {
            "limit": "10",
            "offset": "20",
            "all_versions": "true",
        }
        return httpx.Response(200, json={"items": []})

    clients = RuntimeTestClients(
        KNOWBENCH, oidc_client=FakeOidc(), transport=httpx.MockTransport(handler)
    )
    assert (
        await clients.method_skill_center_incubation_methods(
            "knowbench", "author", limit=10, offset=20, all_versions=True
        )
        == []
    )


@pytest.mark.asyncio
async def test_program_samples_reject_mismatched_pins_and_unverified_claims():
    from uuid import uuid4

    from app.domain.knowbots.managed_capabilities_generated import SampleQuery

    query = SampleQuery(
        source_id=uuid4(),
        version=3,
        digest="sha256:" + "6" * 64,
        baseline_version=1,
        baseline_digest="sha256:" + "8" * 64,
        older_candidate=uuid4(),
    )
    params = query.model_dump(mode="json", exclude_none=True)
    data = dict(
        query=query.model_dump(mode="json"),
        baseline=None,
        candidate=None,
        same_inputs=None,
        same_expectations=None,
        same_outputs=None,
        same_environment=None,
    )

    def handler(request):
        assert request.method == "GET"
        assert request.url.path.endswith(
            "/users/me/formal-method-sources/program-samples"
        )
        assert dict(request.url.params) == {k: str(v) for k, v in params.items()}
        return httpx.Response(200, json=reply)

    clients = RuntimeTestClients(
        KNOWBENCH, oidc_client=FakeOidc(), transport=httpx.MockTransport(handler)
    )
    reply = data
    assert (await clients.program_samples("knowbench", "me", query)).query == query
    for change in (
        dict(query={**params, "baseline_version": 2}),
        dict(query={**params, "older_candidate": str(uuid4())}),
        dict(same_outputs=True),
        dict(same_inputs=True, same_environment=True, same_outputs=True),
        dict(arguments={"orders": []}),
    ):
        reply = {**data, **change}
        with pytest.raises(BadGatewayError):
            await clients.program_samples("knowbench", "me", query)


@pytest.mark.asyncio
async def test_program_interface_rejects_other_pins_extra_fields_and_withdrawal():
    from uuid import uuid4

    from app.application.errors.exceptions import ConcurrencyConflictError

    source = uuid4()
    digest = "sha256:" + "8" * 64
    schema = {"type": "object", "additionalProperties": False}
    data = {
        "source_id": str(source),
        "version": 4,
        "entry": "dates.py",
        "caller_limit": None,
        "digest": digest,
        "program_access": None,
        "contract_digest": "sha256:" + "6" * 64,
        "kind": "function",
        "python": "3.13",
        "name": "Days",
        "purpose": "Check dates",
        "dependencies": [],
        "input_schema": schema,
        "output_schema": schema,
    }
    status = 200

    def handler(request):
        assert request.method == "GET"
        assert request.url.path.endswith(
            f"/users/me/formal-method-sources/programs/{source}/4"
        )
        assert request.url.params["digest"] == digest
        assert request.url.params["entry"] == "dates.py"
        return httpx.Response(status, json=reply)

    clients = RuntimeTestClients(
        KNOWBENCH, oidc_client=FakeOidc(), transport=httpx.MockTransport(handler)
    )

    async def get():
        return await clients.program_interface(
            "knowbench", "me", source, 4, digest, "dates.py"
        )

    reply = data
    assert (await get()).entry == "dates.py"
    for change in (
        {"source_id": str(uuid4())},
        {"version": 5},
        {"entry": "cli"},
        {"digest": "sha256:" + "1" * 64},
        {"content": "private"},
        {"input_schema": {"type": "object"}},
    ):
        reply = {**data, **change}
        with pytest.raises(BadGatewayError):
            await get()
    status = 404
    with pytest.raises(ConcurrencyConflictError):
        await get()


@pytest.mark.asyncio
async def test_start_and_status_use_the_registered_runtime_with_a_cached_token():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "POST":
            body = json.loads(request.content)
            return httpx.Response(
                202, json=result(body["run_id"], "accepted").model_dump(mode="json")
            )
        return httpx.Response(
            200, json=result("knowlab-run-0001", "running").model_dump(mode="json")
        )

    oidc = FakeOidc()
    clients = RuntimeTestClients(
        KNOWBENCH, oidc_client=oidc, transport=httpx.MockTransport(handler)
    )
    started = await clients.start("knowbench", run_request())
    assert started.status == "accepted"
    assert (await clients.status("knowbench", "knowlab-run-0001")).status == "running"
    assert [str(r.url) for r in seen] == [
        "https://knowbench-tls.ns.svc.cluster.local/api/internal/v1/knowbot-runtime/test-runs",
        "https://knowbench-tls.ns.svc.cluster.local/api/internal/v1/knowbot-runtime/test-runs/knowlab-run-0001",
    ]
    assert all(r.headers["authorization"] == "Bearer token-1" for r in seen)
    assert oidc.calls == [
        {
            "scope": "knowbench:testrun",
            "client_id": "knowbench-testrun-client",
            "client_secret": "not-a-real-secret",
        }
    ]
    with pytest.raises(BadRequestError):
        await clients.start("nowhere", run_request())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "error", "code"),
    [
        (httpx.Response(503), ServiceUnavailableError, "knowbench_unavailable"),
        (
            httpx.Response(409, json={"code": "run_conflict"}),
            BadGatewayError,
            "run_conflict",
        ),
        (
            httpx.Response(202, json={"status": "made-up"}),
            BadGatewayError,
            "test_run_contract_invalid",
        ),
        (
            httpx.Response(
                202, json=result("another-run-01", "accepted").model_dump(mode="json")
            ),
            BadGatewayError,
            "run_mismatch",
        ),
    ],
)
async def test_runtime_errors_are_mapped(response, error, code) -> None:
    clients = RuntimeTestClients(
        KNOWBENCH,
        oidc_client=FakeOidc(),
        transport=httpx.MockTransport(lambda _: response),
    )
    with pytest.raises(error) as raised:
        await clients.start("knowbench", run_request())
    assert raised.value.code == code


@pytest.mark.asyncio
async def test_case_outputs_are_read_and_a_404_means_none() -> None:
    """SDD 0037：一条用例的产出；运行方说没有（它自己的 404）回 None。"""
    seen: list[str] = []
    answers = {
        "c1": httpx.Response(
            200,
            json={
                "contract": CONTRACT,
                "run_id": "knowlab-run-0001",
                "case_id": "c1",
                "deliverable": {"path": "底稿/成稿.md", "text": "# 成稿"},
                "steps": [{"step_id": "s1", "outcome": "not_reached"}],
            },
        ),
        "c2": httpx.Response(404, json={"code": "not_found"}),
        "c3": httpx.Response(404, json={"detail": "Not Found"}),
        "c4": httpx.Response(
            200,
            json={"contract": CONTRACT, "run_id": "knowlab-run-0001", "case_id": "c1"},
        ),
        "c5": httpx.Response(200, json={"contract": CONTRACT}),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return answers[request.url.path.split("/")[-2]]

    clients = RuntimeTestClients(
        KNOWBENCH, oidc_client=FakeOidc(), transport=httpx.MockTransport(handler)
    )
    got = await clients.outputs("knowbench", "knowlab-run-0001", "c1")
    assert got is not None and got.deliverable and got.deliverable.text == "# 成稿"
    assert seen == [
        "https://knowbench-tls.ns.svc.cluster.local/api/internal/v1/knowbot-runtime"
        "/test-runs/knowlab-run-0001/cases/c1/outputs"
    ]
    assert await clients.outputs("knowbench", "knowlab-run-0001", "c2") is None
    # 旧版运行方没有这个接口：暂时取不到，不当成「没有」（审读 10-19）
    with pytest.raises(ServiceUnavailableError) as old:
        await clients.outputs("knowbench", "knowlab-run-0001", "c3")
    assert old.value.code == "runtime_outputs_unsupported"
    with pytest.raises(BadGatewayError) as other_case:
        await clients.outputs("knowbench", "knowlab-run-0001", "c4")
    assert other_case.value.code == "run_mismatch"
    with pytest.raises(BadGatewayError) as broken:
        await clients.outputs("knowbench", "knowlab-run-0001", "c5")
    assert broken.value.code == "test_run_contract_invalid"


@pytest.mark.asyncio
async def test_unreachable_runtime_is_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    clients = RuntimeTestClients(
        KNOWBENCH, oidc_client=FakeOidc(), transport=httpx.MockTransport(handler)
    )
    with pytest.raises(ServiceUnavailableError):
        await clients.status("knowbench", "knowlab-run-0001")


@pytest.mark.asyncio
async def test_knowmart_delivery() -> None:
    from app.domain.knowbots.manual_release import manifest_digest

    expected = "sha256:" + manifest_digest({"bindings": [], **manifest()})
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            201,
            json={
                "contract_version": 1,
                "knowbot_id": "kb-1",
                "version": "1",
                "digest": expected,
                "replayed": False,
            },
        )

    client = KnowmartDeliveryClient(
        KNOWMART, oidc_client=FakeOidc(), transport=httpx.MockTransport(handler)
    )
    delivered = await client.deliver(
        delivery_id="knowlab-draft-1",
        owner_subject="user-123",
        knowbot_ref="knowlab-r1",
        manifest=manifest(),
    )
    assert delivered == {
        "knowbot_id": "kb-1",
        "version": "1",
        "digest": expected,
    }
    assert str(seen[0].url).endswith("/api/internal/v1/knowmart/deliveries")
    assert json.loads(seen[0].content)["owner_subject"] == "user-123"
    with pytest.raises(ServiceUnavailableError) as raised:
        await KnowmartDeliveryClient({}).deliver(
            delivery_id="x", owner_subject="u", knowbot_ref="r", manifest={}
        )
    assert raised.value.code == "knowmart_unconfigured"


@pytest.mark.asyncio
async def test_knowmart_public_request_and_stop() -> None:
    """交付可带申请公开、回上架状态；停用某一版走内部接口（SDD 0037）。"""
    from app.domain.knowbots.manual_release import manifest_digest

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/stop") or "/unlisted/" in request.url.path:
            return httpx.Response(204)
        sent_manifest = json.loads(request.content)["manifest"]
        return httpx.Response(
            201,
            json={
                "knowbot_id": "kb-1",
                "version": sent_manifest["version"],
                "digest": "sha256:"
                + manifest_digest(
                    {"bindings": [], **json.loads(request.content)["manifest"]}
                ),
                "listing_status": "pending",
            },
        )

    client = KnowmartDeliveryClient(
        KNOWMART, oidc_client=FakeOidc(), transport=httpx.MockTransport(handler)
    )
    delivered = await client.deliver(
        delivery_id="knowlab-expert-1",
        owner_subject="user-123",
        knowbot_ref="knowlab-r1",
        manifest=manifest("2"),
        request_public=True,
    )
    assert delivered["listing_status"] == "pending"
    assert json.loads(seen[0].content)["request_public"] is True
    await client.deliver(
        delivery_id="knowlab-expert-2",
        owner_subject="user-123",
        knowbot_ref="knowlab-r1",
        manifest=manifest("3"),
    )
    assert "request_public" not in json.loads(seen[1].content)  # 自用不带这一栏
    await client.stop(owner_subject="user-123", knowbot_id="kb-1", version="2")
    await client.set_unlisted(
        owner_subject="user-123",
        knowbot_ref="knowlab-r1",
        version="1",
        outcome="declined",
    )
    assert (seen[3].method, seen[3].url.path) == (
        "PUT",
        "/api/internal/v1/knowmart/owners/user-123/sources/knowlab-r1/unlisted/1",
    )
    assert json.loads(seen[3].content) == {"outcome": "declined"}
    assert seen[2].method == "POST"
    assert seen[2].url.path.endswith(
        "/api/internal/v1/knowmart/owners/user-123/knowbots/kb-1/versions/2/stop"
    )


INCUBATE = relation_env(
    "knowbench",
    "incubate",
    "https://knowbench-tls.ns.svc.cluster.local/api/internal/v1/knowbot-runtime",
)


def _round(incubation_id: str, status: str = "queued") -> dict:
    return {
        "contract": "knowbot-incubation/v1",
        "incubation_id": incubation_id,
        "status": status,
    }


@pytest.mark.asyncio
async def test_incubation_goes_to_knowbench_incubate_and_checks_the_round() -> None:
    from app.domain.knowbots.incubation import IncubationRequestV1
    from tests.test_knowbot_incubation_contract import request as incubation_request

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/incubations"):
            body = json.loads(request.content)
            return httpx.Response(202, json=_round(body["incubation_id"]))
        if request.url.path.endswith("/cancel"):
            return httpx.Response(200, json=_round("knowlab-inc-0001", "cancelled"))
        return httpx.Response(200, json=_round("another-round-0001", "running"))

    oidc = FakeOidc()
    client = KnowbenchIncubationClient(
        INCUBATE, oidc_client=oidc, transport=httpx.MockTransport(handler)
    )
    assert client.configured()
    sent = IncubationRequestV1.model_validate(incubation_request())
    assert (await client.start(sent)).status == "queued"
    assert (await client.cancel("knowlab-inc-0001")).status == "cancelled"
    with pytest.raises(BadGatewayError) as caught:  # 回了别的一轮
        await client.status("knowlab-inc-0001")
    assert caught.value.code == "incubation_mismatch"
    base = "https://knowbench-tls.ns.svc.cluster.local/api/internal/v1/knowbot-runtime"
    assert [(r.method, str(r.url)) for r in seen] == [
        ("POST", f"{base}/incubations"),
        ("POST", f"{base}/incubations/knowlab-inc-0001/cancel"),
        ("GET", f"{base}/incubations/knowlab-inc-0001"),
    ]
    assert json.loads(seen[0].content)["instruction"] == "第 2 步拆成两步"
    assert oidc.calls[0]["scope"] == "knowbench:incubate"
    assert oidc.calls[0]["client_id"] == "knowbench-incubate-client"


@pytest.mark.asyncio
async def test_incubation_without_the_incubate_relation_is_unavailable() -> None:
    client = KnowbenchIncubationClient(KNOWBENCH)  # 只有 testrun 那一组
    assert not client.configured()
    with pytest.raises(ServiceUnavailableError) as caught:
        await client.status("knowlab-inc-0001")
    assert caught.value.code == "incubation_unconfigured"

    def bad(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "nope"})

    broken = KnowbenchIncubationClient(
        INCUBATE, oidc_client=FakeOidc(), transport=httpx.MockTransport(bad)
    )
    with pytest.raises(BadGatewayError) as caught:
        await broken.status("knowlab-inc-0001")
    assert caught.value.code == "incubation_contract_invalid"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "features",
    [
        {},
        {"script": True, "material_read": False},
        {"script": False, "material_read": True},
        {"script": True, "material_read": True},
        {"script": "false"},
        {"material_read": 1},
    ],
)
@pytest.mark.parametrize("version", ["v1", "v2"])
async def test_author_runtime_inventory_requires_matching_structural_evidence(
    features, version
):
    import hashlib

    doc = {
        **features,
        "contract": f"knowbench/consumer-planning/{version}",
        "patterns": dict.fromkeys(
            ("sequence", "join", "independent_review", "object_batch", "conditional"),
            True,
        ),
    }
    body = {
        **doc,
        "digest": "sha256:"
        + hashlib.sha256(
            json.dumps(
                doc, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode()
        ).hexdigest(),
    }

    def handler(request):
        assert request.url.path.endswith("/knowbot-runtime/planning-capabilities")
        return httpx.Response(200, json=body)

    clients = RuntimeTestClients(
        KNOWBENCH, oidc_client=FakeOidc(), transport=httpx.MockTransport(handler)
    )
    if any(type(value) is not bool for value in features.values()):
        with pytest.raises(BadGatewayError):
            await clients.planning_capabilities("knowbench")
        return
    assert await clients.planning_capabilities("knowbench") == {
        "digest": body["digest"],
        "patterns": doc["patterns"],
        "script": features.get("script", False),
        "material_read": features.get("material_read", False),
    }
    body["patterns"]["independent_review"] = False
    with pytest.raises(BadGatewayError):
        await clients.planning_capabilities("knowbench")


@pytest.mark.asyncio
async def test_native_permission_uses_separate_author_route_and_checks_identity():
    calls = []
    iid = "4aa66046-1ca9-42f7-b409-6cc7dfce68a8"
    run = "knowlab-run-0001"
    owner = "author:one"
    binding = dict(
        case_id="c1",
        target_state_version=2,
        approval_kind="codex",
        subject_digest="a" * 64,
    )
    given = TrialPermissionDecision.model_validate(
        dict(**binding, decision="cancel", owner_subject=owner)
    )

    def handler(req):
        assert req.url.path.endswith(f"/test-runs/{run}/permissions/{iid}")
        calls.append(req.method)
        if req.method == "GET":
            assert req.url.params["owner_subject"] == owner
        else:
            assert json.loads(req.content) == given.model_dump()
        decided = len(calls) > 1
        return httpx.Response(
            200,
            json=dict(
                **binding,
                run_id=run if len(calls) < 4 else "other-run",
                interaction_id=iid,
                expires_at="2099-01-01T00:00:00Z",
                choices=[] if decided else ["cancel"],
                decision="cancel" if decided else None,
                subject={} if decided else {"approval_kind": "codex"},
            ),
        )

    clients = RuntimeTestClients(
        KNOWBENCH, oidc_client=FakeOidc(), transport=httpx.MockTransport(handler)
    )
    assert (await clients.permission("knowbench", run, iid, owner)).choices == (
        "cancel",
    )
    receipt = await clients.permission("knowbench", run, iid, owner, given)
    assert receipt.decision == "cancel"
    assert await clients.permission("knowbench", run, iid, owner) == receipt
    with pytest.raises(BadGatewayError):
        await clients.permission("knowbench", run, iid, owner)
    assert calls == ["GET", "POST", "GET", "GET"]


@pytest.mark.asyncio
async def test_selected_operation_requires_the_same_source_and_installation():
    from app.domain.knowbots.formal_method_admission import FormalMethodSource

    selected = dict(
        asset_id="7346afa9-7309-4b5a-9617-8492db589bf0",
        asset_revision=3,
        kind="mcp",
        license_basis="reviewed",
        source="https://sample.example.test/mcp",
        entry="inspect",
        version="2",
        digest="sha256:" + "7" * 64,
    )
    response = dict(
        source=selected,
        input_schema={"type": "object"},
        output_schema=None,
        callers=["host"],
    )
    ref = FormalMethodSource.model_validate(selected).fingerprint()

    def handler(request):
        assert request.method == "GET"
        assert request.url.path.endswith(
            "/users/author/formal-method-sources/operations/" + ref
        )
        return httpx.Response(200, json=response)

    client = RuntimeTestClients(
        KNOWBENCH, oidc_client=FakeOidc(), transport=httpx.MockTransport(handler)
    )
    value = await client.operation_interface("knowbench", "author", ref)
    assert value.callers == ("host",) and value.output_schema is None
    for change in (
        dict(asset_revision=4),
        dict(entry="check"),
        dict(license_basis="pending"),
        dict(version="3"),
    ):
        response["source"] = {**selected, **change}
        with pytest.raises(BadGatewayError):
            await client.operation_interface("knowbench", "author", ref)
