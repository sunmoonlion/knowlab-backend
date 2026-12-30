from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.infrastructure.external import method_holding as wire
from scripts.record_method_holding import author_notice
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
