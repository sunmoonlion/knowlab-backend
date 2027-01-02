"""调 knowbase 的公共底子（knowbase_client）与数据第四版客户端（user-data/v2）：
用户令牌与服务身份两条路、拒绝与不可达。"""

from __future__ import annotations

import httpx
import pytest

from app.application.errors.exceptions import ServiceUnavailableError
from app.infrastructure.external.knowbase_client import KnowbaseRefused
from app.infrastructure.external.knowbase_data_v2 import KnowbaseDataV2

URL = "https://knowbase.internal"
RELATIONS = ("user-data-read", "user-data-grant-test")


def environ(**changes: str) -> dict[str, str]:
    env = {"KNOWBASE_INTERNAL_URL": URL}
    for relation in RELATIONS:
        key = "KNOWBASE_" + relation.upper().replace("-", "_") + "_SERVICE_"
        env |= {
            key + "CLIENT_ID": f"{relation}-client",
            key + "CLIENT_SECRET": "secret",
            key + "SCOPE": f"knowbase:{relation}",
            key
            + "DISCOVERY_URL": "https://casdoor.internal/.well-known/openid-configuration",
            key + "BACKCHANNEL_ENDPOINT": "https://casdoor.internal",
        }
    return env | changes


class FakeOidc:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def exchange_client_credentials(self, **values: str) -> dict[str, object]:
        self.calls.append(values["scope"])
        return {"access_token": f"svc-{values['scope']}", "expires_in": 300}


def client(answer, **env: str) -> tuple[KnowbaseDataV2, list[httpx.Request], FakeOidc]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return answer(request)

    oidc = FakeOidc()
    return (
        KnowbaseDataV2(
            environ(**env), transport=httpx.MockTransport(handler), oidc_client=oidc
        ),
        seen,
        oidc,
    )


async def test_user_calls_carry_the_user_token():
    kb, seen, oidc = client(lambda r: httpx.Response(200, json={"id": "r1"}))
    assert await kb.resolution("user-tok", "r/../x") == {"id": "r1"}
    request = seen[0]
    assert request.method == "GET"
    assert request.headers["authorization"] == "Bearer user-tok"
    # 编号原样当一段路径，不能拼出别的路径
    assert request.url.raw_path == b"/api/internal/v2/user-data/resolutions/r%2F..%2Fx"
    assert oidc.calls == []  # 用户的事不用服务身份


async def test_service_calls_use_their_own_relation_and_cache_the_token():
    kb, seen, oidc = client(
        lambda r: httpx.Response(
            201,
            json={
                "grant_id": "g1",
                "ref": "t5:c1",
                "reviewed": None,
                "executor_app": "knowbench",
                "process": "test",
                "beneficiary": "alice",
            },
        )
    )
    for _ in range(2):
        await kb.case_grant(
            owner="alice", ref="t5:c1", items=[], ttl_seconds=600, reviewed=None
        )
    await kb.refresh("alice", "r1")
    assert oidc.calls == ["knowbase:user-data-grant-test", "knowbase:user-data-read"]
    assert seen[0].headers["authorization"] == (
        "Bearer svc-knowbase:user-data-grant-test"
    )
    assert [r.url.path for r in seen] == [
        "/api/internal/v2/user-data/service/run-grants",
        "/api/internal/v2/user-data/service/run-grants",
        "/api/internal/v2/user-data/service/resolutions/r1/refresh",
    ]
    assert seen[2].url.params["subject"] == "alice"


async def test_refusals_keep_knowbases_code_and_failures_are_unavailable():
    kb, _, _ = client(
        lambda r: httpx.Response(409, json={"code": "stale", "message": "x"})
    )
    with pytest.raises(KnowbaseRefused) as refused:
        await kb.revise_needs("user-tok", "r1", [])
    assert (refused.value.status, refused.value.code) == (409, "stale")
    kb, _, _ = client(lambda r: httpx.Response(503, json={}))
    with pytest.raises(ServiceUnavailableError) as down:
        await kb.resolution("user-tok", "r1")
    assert down.value.code == "knowbase_unavailable"

    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    kb, _, _ = client(unreachable)
    with pytest.raises(ServiceUnavailableError):
        await kb.resolution("user-tok", "r1")
    kb, _, _ = client(lambda r: httpx.Response(204))
    await kb.revoke_case_grant("g1")  # 没有回包也算成了


@pytest.mark.parametrize(
    "env",
    [
        {"KNOWBASE_INTERNAL_URL": ""},
        {"KNOWBASE_INTERNAL_URL": "http://knowbase.internal"},  # 只走 https
    ],
)
async def test_without_a_knowbase_address_nothing_is_sent(env):
    kb, seen, _ = client(lambda r: httpx.Response(200, json={}), **env)
    with pytest.raises(ServiceUnavailableError) as caught:
        await kb.resolution("user-tok", "r1")
    assert caught.value.code == "knowbase_unconfigured" and seen == []


async def test_a_missing_service_relation_is_unconfigured():
    kb, seen, _ = client(
        lambda r: httpx.Response(200, json={}),
        KNOWBASE_USER_DATA_READ_SERVICE_SCOPE="knowbase:something-else",
    )
    with pytest.raises(ServiceUnavailableError) as caught:
        await kb.refresh("alice", "r1")
    assert caught.value.code == "knowbase_unconfigured" and seen == []


@pytest.mark.parametrize("status", [200, 202, 307])
async def test_only_completed_revocation_is_acknowledged(status, monkeypatch):
    from unittest.mock import AsyncMock

    from app.application.errors.exceptions import BadGatewayError
    from app.infrastructure.external.knowbase_delivery import KnowbaseDelivery

    svc = KnowbaseDelivery(
        environ(), transport=httpx.MockTransport(lambda req: httpx.Response(status))
    )
    monkeypatch.setattr(svc, "_service_token", AsyncMock(return_value="fixture"))
    with pytest.raises((BadGatewayError, ServiceUnavailableError)):
        await svc.end_platform(
            subject="author", kind="test", ref="test-1", reason="cancel"
        )


async def test_frozen_and_output_receipts_preserve_reference_identity(monkeypatch):
    from unittest.mock import AsyncMock

    from app.application.errors.exceptions import BadGatewayError
    from app.infrastructure.external.knowbase_delivery import KnowbaseDelivery

    svc = KnowbaseDelivery(environ())
    monkeypatch.setattr(svc, "_service_token", AsyncMock(return_value="fixture"))
    row = {
        "material_id": "sample",
        "version_no": 2,
        "sha256": "a" * 64,
        "basis_ref": "expert:sample@1",
        "license": "self",
    }
    for response in ([], [row], [row, None], [{}]):
        monkeypatch.setattr(svc, "_send", AsyncMock(return_value=(200, response, {})))
        if response == [] or response == [row]:
            assert await svc.freeze("sample", "1", author="author") == response
        else:
            with pytest.raises(BadGatewayError):
                await svc.freeze("sample", "1", author="author")
    for version in [None, False, 0, "2", 2]:
        receipt = {"material_id": "sample"}
        if version is not None:
            receipt["version_no"] = version
        monkeypatch.setattr(svc, "_send", AsyncMock(return_value=(201, receipt, {})))
        call = svc.write_output(
            beneficiary="author",
            task_ref="task",
            run_ref="run",
            name="name",
            content=b"x",
            expert_id="m",
            expert_version="1",
        )
        if type(version) is int and version > 0:
            assert await call == receipt
        else:
            with pytest.raises(BadGatewayError):
                await call


@pytest.mark.parametrize("ttl", [True, float("inf"), float("nan"), 10**400])
async def test_invalid_service_lifetime_is_never_cached(ttl):
    from unittest.mock import AsyncMock

    api, _, oidc = client(lambda req: httpx.Response(200, json={}))
    oidc.exchange_client_credentials = AsyncMock(
        side_effect=[
            {"access_token": "invalid", "expires_in": ttl},
            {"access_token": "valid", "expires_in": 60},
        ]
    )
    with pytest.raises(ServiceUnavailableError):
        await api._service_token("user-data-read")
    assert await api._service_token("user-data-read") == "valid"
    assert oidc.exchange_client_credentials.await_count == 2


@pytest.mark.parametrize(
    "patch",
    [
        dict(kind="rerun"),
        dict(ref="other"),
        dict(live=True),
        dict(live=-1),
        dict(live="1"),
    ],
)
async def test_delivery_process_requires_exact_receipt(monkeypatch, patch):
    from unittest.mock import AsyncMock

    from app.application.errors.exceptions import BadGatewayError
    from app.infrastructure.external.knowbase_delivery import KnowbaseDelivery

    svc = KnowbaseDelivery(environ())
    monkeypatch.setattr(svc, "_service_token", AsyncMock(return_value="fixture"))
    monkeypatch.setattr(
        svc,
        "_send",
        AsyncMock(
            return_value=(200, dict(kind="review", ref="one", live=1) | patch, {})
        ),
    )
    with pytest.raises(BadGatewayError):
        await svc.platform_consent_live(subject="author", kind="review", ref="one")


@pytest.mark.parametrize(
    "patch",
    [
        dict(use="platform:knowlab:review:two"),
        dict(version_no=True),
        dict(material_id="other"),
        dict(version_no=2),
    ],
)
async def test_delivery_process_checks_material_and_version(monkeypatch, patch):
    from unittest.mock import AsyncMock

    from app.application.errors.exceptions import BadGatewayError
    from app.infrastructure.external.knowbase_delivery import KnowbaseDelivery

    svc = KnowbaseDelivery(environ())
    entry = dict(material_id="one", version_no=1)
    monkeypatch.setattr(
        svc,
        "_send",
        AsyncMock(
            return_value=(
                201,
                [dict(use="platform:knowlab:review:one", **entry) | patch],
                {},
            )
        ),
    )
    with pytest.raises(BadGatewayError):
        await svc.consent_platform("fixture", kind="review", ref="one", items=[entry])


async def test_industry_unavailable_preserves_draft_before_sending(monkeypatch):
    from unittest.mock import AsyncMock

    from app.infrastructure.external import knowbase_data_v2 as api

    client = KnowbaseDataV2()
    send = AsyncMock()
    monkeypatch.setattr(client, "_send", send)
    monkeypatch.setattr(api, "classification_client", lambda: None)
    with pytest.raises(KnowbaseRefused) as failure:
        await client.revise_needs(
            "token",
            "resolution",
            [{"industry": "ind_0021", "classification_revision": 3}],
        )
    assert failure.value.code == "classification_pending"
    send.assert_not_called()


@pytest.mark.parametrize(
    "error", [None, "missing", "changed", "bad_type", "other", "empty", "wrong_process"]
)
async def test_reviewed_grant_receipt_belongs_to_this_request(error):
    import json
    from uuid import uuid4

    from app.domain.edition_request import Reviewed

    reviewed = Reviewed(resolution_id=uuid4(), revision=1)
    expected = reviewed.model_dump(mode="json")
    ref = "exact"
    receipt = dict(
        grant_id="g",
        reviewed=expected,
        ref=ref,
        process="test",
        executor_app="knowbench",
        beneficiary="alice",
    )
    if error == "missing":
        del receipt["reviewed"]
    elif error == "changed":
        receipt["reviewed"] = {**expected, "revision": 2}
    elif error == "bad_type":
        receipt["reviewed"] = {**expected, "revision": True}
    elif error == "other":
        receipt["ref"] = "wrong"
    elif error == "empty":
        receipt["grant_id"] = {}
    elif error == "wrong_process":
        receipt["process"] = "platform"
    kb, seen, _ = client(lambda _: httpx.Response(201, json=receipt))
    issue = kb.case_grant(
        owner="alice", ref=ref, items=[], ttl_seconds=300, reviewed=reviewed
    )
    if error:
        with pytest.raises(ServiceUnavailableError) as exc:
            await issue
        assert exc.value.code == "grant_unconfirmed"
    else:
        assert await issue == "g"
    [request] = seen
    assert request.method == "POST"
    payload = json.loads(request.content)
    assert payload["reviewed"] == expected
