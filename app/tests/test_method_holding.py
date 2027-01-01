from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.infrastructure.external import method_holding as wire
from app.infrastructure.external.author_method import author_notice
from tests.test_formal_method_service import OWNER, freeze_command, setup


@pytest.mark.asyncio
async def test_author_proof_and_uncertain_delivery(monkeypatch):
    _, runtime, service, mid, cmd = await setup()
    await service.validate(OWNER, str(mid), cmd)
    runtime.complete(cmd.run_id)
    record = await service.freeze(OWNER, str(mid), 1, freeze_command(cmd))
    n = author_notice(record)
    assert n.operation == cmd.run_id and n.author == n.subject == OWNER
    assert n.inputs and n.outputs and "procedure" not in n.model_dump()
    with pytest.raises(ValueError):
        author_notice(replace(record, command_digest="sha256:" + "0" * 64))
    with pytest.raises(ValueError):
        author_notice(
            replace(record, provenance={**record.provenance, "confirmed_by": "other"})
        )

    client = AsyncMock()
    monkeypatch.setattr(wire, "service_relation", lambda *args: object())
    monkeypatch.setattr(wire, "ServiceClient", lambda *args, **kwargs: client)
    missing = 404, {"code": "holding_receipt_missing"}
    actual = dict(
        n.model_dump(
            mode="json",
            include={"digest", "proof", "operation", "method_id", "version", "kind"},
        ),
        conflict=False,
        payload_sha256=wire.fingerprint(n.model_dump(mode="json")),
        holding_id=str(uuid4()),
        origin_id=str(uuid4()),
    )
    client.request.side_effect = [
        missing,
        (404, {}),
        missing,
        TimeoutError(),
        (200, actual),
        (200, {**actual, "version": 2}),
    ]
    with pytest.raises(ValueError):
        await wire.handoff(n)
    with pytest.raises(ValueError):
        await wire.handoff(n, record_new=True)
    with pytest.raises(TimeoutError):
        await wire.handoff(n, record_new=True)
    assert (await wire.handoff(n, record_new=True)).operation == n.operation
    with pytest.raises(ValueError):
        await wire.handoff(n, record_new=True)
    assert [a.args[0] for a in client.request.await_args_list] == [
        "GET",
        "GET",
        "GET",
        "POST",
        "GET",
        "GET",
    ]


@pytest.mark.asyncio
async def test_owner_only_can_update_classification_without_editing_the_frozen_version(
    monkeypatch,
):
    from copy import deepcopy
    from types import SimpleNamespace

    import httpx

    import app.interfaces.http.middleware.auth as auth
    from app.interfaces.endpoints import knowbot_routes as routes
    from app.main import app
    from tests.test_auth_routes_security import FakeAuthService
    from tests.test_auth_routes_security import session as browser_session
    from tests.test_knowbot_workdraft_routes import WEB, WEB_SID

    _, runtime, service, mid, cmd = await setup()
    await service.validate(OWNER, str(mid), cmd)
    runtime.complete(cmd.run_id)
    version = await service.freeze(OWNER, str(mid), 1, freeze_command(cmd))
    before = deepcopy(version)
    label = f"/api/web/v1/method-units/{mid}/formal-versions/1/classification"
    submit = dict(
        operation=str(uuid4()),
        digest=version.digest,
        expected_revision=0,
        classification_revision=1,
        service_industries=[],
        specialties=[],
    )
    monkeypatch.setattr(
        auth,
        "web_auth_service",
        FakeAuthService({"member": browser_session("web", "profile:read")}),
    )
    app.dependency_overrides[routes.formal_service] = lambda: service
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            client.cookies.set(WEB_SID, "member")
            assert (await client.post(label, json=submit)).status_code == 403
            res = await client.post(
                label, json={**submit, "subject": OWNER}, headers=WEB
            )
            assert res.status_code == 422, res.text
            assert (
                await client.post(
                    label, json={**submit, "digest": "sha256:" + "5" * 64}, headers=WEB
                )
            ).status_code == 409
            app.dependency_overrides[routes.get_web_current_user] = lambda: (
                SimpleNamespace(subject="other")
            )
            assert (await client.get(label)).status_code == 404
            assert (
                await client.post(label, json=submit, headers=WEB)
            ).status_code == 404
            app.dependency_overrides.pop(routes.get_web_current_user)
            assert (
                await client.get(label.replace(str(mid), str(uuid4())))
            ).status_code == 404
            assert await service.get(OWNER, str(mid), 1) == before
    finally:
        app.dependency_overrides.pop(routes.formal_service, None)
        app.dependency_overrides.pop(routes.get_web_current_user, None)


@pytest.mark.asyncio
async def test_author_classification_recovers_exact_receipt_without_a_second_write(
    monkeypatch,
):
    from app.application.errors.exceptions import BadGatewayError
    from app.infrastructure.external import author_method as client

    _, runtime, service, mid, cmd = await setup()
    await service.validate(OWNER, str(mid), cmd)
    runtime.complete(cmd.run_id)
    record = await service.freeze(OWNER, str(mid), 1, freeze_command(cmd))
    note = author_notice(record)
    change = client.ClassifyVersion(
        digest=note.digest,
        expected_revision=0,
        classification_revision=3,
        operation=uuid4(),
        service_industries=("ind_0021",),
        specialties=("spc_1111",),
    )
    proof = wire.fingerprint(note.model_dump(mode="json"))
    answer = dict(
        author_operation=str(note.operation),
        payload_sha256=proof,
        operation=str(change.operation),
        assignment=dict(
            revision=1,
            classification_revision=3,
            affiliations={"ind_0021": ["spc_1111"]},
            paths=["银行 / 授信评估"],
        ),
    )
    service_client = AsyncMock()
    monkeypatch.setattr(client, "service_relation", lambda *args: object())
    monkeypatch.setattr(client, "ServiceClient", lambda *args, **kwargs: service_client)
    options = AsyncMock(return_value=None)
    monkeypatch.setattr(client, "specialty_options", options)
    service_client.request.side_effect = [
        TimeoutError(),
        (200, {**answer, "operation": str(uuid4())}),
        (200, {**answer, "author_operation": str(uuid4())}),
        (200, {**answer, "payload_sha256": "sha256:" + "2" * 64}),
        (200, answer),
        (200, answer),
    ]
    with pytest.raises(TimeoutError):
        await client.classification(record, change=change)
    for _ in range(3):
        with pytest.raises(BadGatewayError):
            await client.classification(record, operation=change.operation)
    receipt = await client.classification(record, operation=change.operation)
    assert receipt["assignment"] == answer["assignment"]
    assert receipt["reference"] == dict(
        method_id=str(mid), version=1, digest=note.digest
    )
    options.assert_not_awaited()
    assert await client.classification(record) == {**receipt, "vocabulary": None}
    path = f"/api/internal/v1/method-holdings/author/{note.operation}/classification"
    calls = service_client.request.await_args_list
    assert calls[0].args == ("POST", path)
    assert calls[0].kwargs["json"] == {
        **change.model_dump(mode="json", exclude={"digest"}),
        "payload_sha256": proof,
    }
    assert [c.args for c in calls[1:]] == [
        ("GET", f"{path}?operation={change.operation}")
    ] * 4 + [("GET", path)]
