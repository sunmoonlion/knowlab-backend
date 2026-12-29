"""The workshop never registers twice, even if the center's reply was lost."""

import json
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest

from app.application.errors.exceptions import (
    BadGatewayError,
    ConcurrencyConflictError,
    NotFoundError,
    ServiceUnavailableError,
    ValidationError,
)
from app.application.services.formal_methods import FormalMethodService
from app.application.services.method_drafts import (
    CreateMethodDraftIn,
    MethodDraftService,
    PatchMethodDraftIn,
)
from app.application.services.workshop_editor import WorkshopEditor
from app.domain.knowbots.managed_capabilities_generated import ProgramInterface
from app.domain.knowbots.manual_release import manifest_digest
from app.domain.knowbots.tool_candidate import AdoptProgram, EditProgram, ResolveProgram
from app.infrastructure.external.knowbot_clients import RuntimeTestClients
from app.infrastructure.external.workshop_editor import WorkshopEditorClient
from app.infrastructure.repositories.knowbots import SqlKnowlabRepository
from app.infrastructure.repositories.program_references import referencing_drafts
from tests.knowbot_fakes import OWNER
from tests.test_knowbot_repository_db import db as db

BASE = "https://knowbench-tls.example.test/api/internal/v1/knowbot-runtime"


def schema(name):
    return {
        "type": "object",
        "properties": {name: {"type": "string"}},
        "additionalProperties": False,
        "required": [name],
    }


def assets():
    contract = dict(
        purpose="Check",
        entrypoint=dict(kind="script_file", path="main.py"),
        environment=dict(runtime="python", version="3.13", dependencies=[]),
        input_schema=schema("order"),
        output_schema=schema("receipt"),
    )
    source = dict(
        kind="registered_script",
        source=str(uuid4()),
        version="1",
        entry="main.py",
        license_basis="owner",
        asset_id=None,
        asset_revision=None,
        digest="sha256:" + "b" * 64,
    )
    program = ProgramInterface.model_validate(
        dict(
            caller_limit=None,
            program_access=dict(
                requirement_id="program-execute",
                capability_ref="isolated-script",
                version="1",
                operations=["execute"],
                resources=[],
                data_transfer=dict(
                    destination="https://sandbox.example.test",
                    argument_fields=["order"],
                    purpose="Check",
                ),
            ),
            name="Delivery",
            source_id=source["source"],
            version=1,
            entry=source["entry"],
            kind="script_file",
            purpose="Check",
            digest=source["digest"],
            contract_digest="sha256:" + manifest_digest(contract),
            python="3.13",
            dependencies=[],
            input_schema=contract["input_schema"],
            output_schema=contract["output_schema"],
        )
    )
    return contract, source, program


def form():
    return dict(
        revision=0,
        origin=None,
        fields=dict(
            launch=dict(kind="script_file"),
            manual=[],
            filename=None,
            name="Delivery",
            purpose="Check",
            content="print(1)",
            python_version="3.13",
            dependencies="",
            entrypoint_path="main.py",
            input_schema=json.dumps(schema("order")),
            output_schema=json.dumps(schema("receipt")),
        ),
    )


@pytest.mark.parametrize("interrupt", ["lost", "edited", "revoked", "none"])
async def test_one_registration_across_save_conflict(db, interrupt):
    contract, source, program = assets()
    multiple = interrupt == "none"
    if multiple:
        contract = dict(
            contract,
            alternatives=[
                dict(
                    kind="function",
                    path="main.py",
                    name="issue",
                    bindings={"order": "order"},
                    result_field=None,
                )
            ],
        )
        source["entry"] = "function:issue"
        program = program.model_copy(
            update=dict(
                entry=source["entry"],
                kind="function",
                contract_digest="sha256:" + manifest_digest(contract),
            )
        )
    runtime = RuntimeTestClients()
    runtime.formal_method_sources = AsyncMock(return_value={"items": [source]})
    runtime.program_interface = AsyncMock(return_value=program)
    key, trial, op = uuid4(), uuid4(), uuid4()
    pin = dict(draft_id=str(key), revision=1, stamp="a" * 64, digest=source["digest"])
    snapshot = dict(
        draft_id=str(key),
        revision=1,
        stamp=pin["stamp"],
        operation_id=None,
        fields=form()["fields"],
        origin=None,
        latest=None,
        compared=None,
        saved=None,
        updated_at="2026-12-20T10:30:00Z",
    )
    saved = dict(
        source_id=source["source"],
        version=1,
        kind="script",
        name="Delivery",
        digest=source["digest"],
        program_contract=contract,
    )
    commands = []
    verified_inputs = False
    capacity = {"waiting_for_capacity": False}
    requested = "3.13"
    observed = dict(version="3.13.14", fingerprint="c" * 64)
    async with db() as session:
        repo = SqlKnowlabRepository(session)
        drafts = MethodDraftService(repo)
        methods = FormalMethodService(repo, runtime)
        view = await drafts.create(
            OWNER, CreateMethodDraftIn(title="Check orders", method_kind="tool")
        )
        mid = view["method_id"]
        revision = view["revision"]

        async def serve(request: httpx.Request) -> httpx.Response:
            assert not session.in_transaction()
            assert request.headers["Authorization"] == "Bearer user-only"
            assert request.headers["X-Owner-Digest"] == "owner"
            if request.method == "GET":
                assert (
                    request.url.path.endswith("/program-editor/originals")
                    and not request.content
                )
                return httpx.Response(200, json={"items": [], "after": None})
            cmd = json.loads(request.content)
            action = cmd["action"]
            commands.append(action)
            if action == "save":
                result = snapshot
            elif action == "candidate":
                result = dict(
                    source=dict(
                        **pin,
                        origin=None,
                        name="Delivery",
                        kind="script",
                        program_contract=contract,
                    ),
                    program_access=program.model_dump(mode="json")["program_access"],
                    baseline=True,
                )
            elif action == "trials":
                result = dict(
                    trial_id=str(trial),
                    task_id=str(uuid4()),
                    attempt_id=str(uuid4()),
                    event_id=str(uuid4()),
                    created_at="2026-12-20T10:32:00Z",
                    state="succeeded",
                    **capacity,
                    source=pin,
                    entry=program.kind,
                    **({"entry_key": program.entry} if multiple else {}),
                    requested_python=requested,
                    verified_environment=observed,
                    arguments={"order": "42"},
                    expected={"receipt": "sent"},
                    actual={"receipt": "sent"},
                    comparison="matched",
                    received_inputs=[
                        {"name": "arguments.json", "bytes": 14, "sha256": "1" * 64}
                    ]
                    if verified_inputs
                    else None,
                    amount="0",
                    fee_confirmed=False,
                    seconds="1",
                    currency="CNY",
                    payment="simulation",
                    maximum="1",
                    failure=None,
                    capture={"stdout": "complete", "stderr": "complete"},
                    exit_code=0,
                    can_stop=False,
                    has_older=False,
                )
            else:
                assert action in ("adopt", "check_adoption")
                assert cmd["operation_id"] == str(op)
                assert cmd["review"]["trial_id"] == str(trial)
                assert cmd["review"]["entry"] == program.entry
                if action == "adopt":
                    if interrupt == "lost":
                        raise httpx.ReadTimeout("lost")
                    if interrupt == "edited":
                        async with db() as other:
                            await MethodDraftService(SqlKnowlabRepository(other)).patch(
                                OWNER,
                                mid,
                                PatchMethodDraftIn(
                                    revision=revision, elements={"title": "Newer"}
                                ),
                            )
                    if interrupt == "revoked":
                        runtime.formal_method_sources = AsyncMock(
                            return_value={"items": []}
                        )
                result = dict(snapshot, fields=None, operation_id=str(op), saved=saved)
            return httpx.Response(
                200,
                json=dict(
                    workdraft_id=request.url.path.split("/")[-2],
                    draft_id=str(key),
                    request_digest=manifest_digest(cmd),
                    result=result,
                ),
            )

        client = WorkshopEditorClient(
            BASE,
            AsyncMock(return_value="user-only"),
            "owner",
            transport=httpx.MockTransport(serve),
        )
        editor = WorkshopEditor(methods, client, OWNER, mid)
        with pytest.raises(ConcurrencyConflictError):
            await editor.originals(revision, None)

        def edit(action, **changes):
            return EditProgram(
                revision=revision, draft_id=key, command=dict(action=action, **changes)
            )

        opening = edit("open")
        assert (await editor.edit(opening))["state"] == "empty"
        with pytest.raises(NotFoundError):
            await WorkshopEditor(methods, client, "other", mid).edit(opening)
        with pytest.raises(ValidationError):
            await editor.edit(edit("save", body={**form(), "operation_id": str(op)}))
        assert not commands
        assert (await editor.edit(edit("save", body=form())))["result"] == snapshot
        with pytest.raises(ConcurrencyConflictError):
            await drafts.delete(OWNER, mid, revision)
        preview = await editor.edit(edit("candidate", revision=1, stamp=pin["stamp"]))
        suggested = preview["suggested"]
        assert isinstance(suggested, dict)
        adoption = AdoptProgram.model_validate(
            dict(
                revision=revision,
                draft_id=key,
                candidate_revision=1,
                stamp=pin["stamp"],
                digest=pin["digest"],
                operation_id=op,
                trial_id=trial,
                binding=dict(
                    **suggested,
                    program_access=preview["program_access"],
                    instructions="Check order",
                    stop_conditions=["No data"],
                    entry=program.entry,
                    ai_role="not_required",
                    contract_digest=preview["contract_digest"],
                ),
            )
        )
        with pytest.raises(ValidationError):
            await editor.edit(
                EditProgram(
                    revision=revision,
                    draft_id=key,
                    command=adoption.command(query=False),
                )
            )
        bad = adoption.model_copy(
            update={"binding": adoption.binding.model_copy(update={"entry": "wrong"})}
        )
        with pytest.raises(ValidationError):
            await editor.adopt(bad)
        with pytest.raises(ConcurrencyConflictError):
            await editor.adopt(adoption)
        assert "adopt" not in commands
        verified_inputs = True
        if interrupt == "none":
            swapped = adoption.model_copy(
                update={
                    "binding": adoption.binding.model_copy(
                        update={"entry": "script_file"}
                    )
                }
            )
            with pytest.raises(ConcurrencyConflictError):
                await editor.adopt(swapped)
            verified = observed
            for invalid in [None, dict(verified, version="3.12.1")]:
                observed = invalid
                with pytest.raises(BadGatewayError):
                    await editor.adopt(adoption)
            observed = verified
            for invalid_flag in [{}, {"waiting_for_capacity": True}]:
                capacity = invalid_flag
                with pytest.raises(BadGatewayError):
                    await editor.adopt(adoption)
            capacity = {"waiting_for_capacity": False}
            requested = "3.13.14"
            with pytest.raises(ConcurrencyConflictError):
                await editor.adopt(adoption)
            assert "adopt" not in commands
            requested = "3.13"
            assert (await editor.adopt(adoption))["state"] == "bound"
        else:
            with pytest.raises(
                ServiceUnavailableError
                if interrupt == "lost"
                else ConcurrencyConflictError
            ):
                await editor.adopt(adoption)
            revision += int(interrupt == "edited")
            if interrupt == "revoked":
                runtime.formal_method_sources = AsyncMock(
                    return_value={"items": [source]}
                )
            restored = await editor.edit(
                EditProgram(revision=revision, command={"action": "open"})
            )
            assert restored["state"] == "registered" and restored["registered"] == saved
            original = restored["intent"]
            assert isinstance(original, dict) and original["operation_id"] == str(op)
            assert commands.count("check_adoption") == int(interrupt == "lost")
            assert (await editor.adopt(adoption)) == restored
            if interrupt == "edited":
                with pytest.raises(ConcurrencyConflictError):
                    await editor.resolve(
                        ResolveProgram(
                            operation_id=op, revision=revision - 1, action="bind"
                        )
                    )
            assert (
                await editor.resolve(
                    ResolveProgram(operation_id=op, revision=revision, action="bind")
                )
            )["state"] == "bound"
        assert (await editor.adopt(adoption))["bound_revision"] == revision + 1
        assert await editor.originals(revision + 1, None) == {
            "items": [],
            "after": None,
        }
        with pytest.raises(NotFoundError):
            await WorkshopEditor(methods, client, "other", mid).originals(
                revision + 1, None
            )
        with pytest.raises(ConcurrencyConflictError):
            await editor.originals(revision, None)
        found = await editor.edit(
            EditProgram(
                revision=revision + 1, lookup_operation=op, command={"action": "open"}
            )
        )
        looked_up = found["intent"]
        assert isinstance(looked_up, dict)
        assert found["state"] == "bound" and looked_up["trial_id"] == str(trial)
        with pytest.raises(ValidationError):
            await editor.edit(
                edit("save", body=form()).model_copy(update={"lookup_operation": op})
            )
        with pytest.raises(ConcurrencyConflictError):
            await editor.adopt(bad)
        assert commands.count("adopt") == 1
        current = await drafts.get(OWNER, mid)
        assert current["revision"] == revision + 1
        assert current["draft_contract"]["access_ceiling"] == [
            preview["program_access"]
        ]
        assert current["draft_contract"]["procedure"]["implementation"][
            "requirement_ids"
        ] == ["program-execute"]
        assert current["source"]["source"] == source["source"]
        sid = UUID(source["source"])
        args = (sid, 1, source["digest"])
        inventory, (link,) = await referencing_drafts(session, OWNER, *args, None)
        assert inventory.total == 1
        assert (str(link.method_id), link.revision, link.title) == (
            mid,
            revision + 1,
            current["draft_contract"]["title"],
        )
        same, rest = await referencing_drafts(session, OWNER, *args, link.method_id)
        assert same == inventory and not rest
        for author, version, digest in (
            ("other", 1, source["digest"]),
            (OWNER, 2, source["digest"]),
            (OWNER, 1, "sha256:" + "f" * 64),
        ):
            empty, links = await referencing_drafts(
                session, author, sid, version, digest, None
            )
            assert empty.total == 0 and not links
        assert current["draft_contract"]["title"] == (
            "Newer" if interrupt == "edited" else "Check orders"
        )


async def test_program_inventory_includes_revisions_beyond_first_page(db):
    _, pin, _ = assets()
    args = (OWNER, UUID(pin["source"]), 1, pin["digest"])
    body = {"studio_binding": {"source": pin}}
    contract = {
        "method_kind": "tool",
        "title": "Order",
        "procedure": {"kind": "direct", "implementation": pin},
    }
    async with db() as session:
        repo = SqlKnowlabRepository(session)
        ids = sorted(uuid4() for _ in range(15))
        drafts = []
        for method in ids:
            await repo.create_method(method, OWNER)
            drafts.append(
                await repo.create_method_workdraft(
                    method_id=method,
                    owner_subject=OWNER,
                    body=body,
                    draft_contract=contract,
                )
            )
        inventory, first = await referencing_drafts(session, *args, None)
        assert inventory.total == len(ids)
        assert [link.method_id for link in first] == ids[:13]
        same, tail = await referencing_drafts(session, *args, first[11].method_id)
        assert same == inventory and [link.method_id for link in tail] == ids[12:]
        await repo.update_workdraft(drafts[-1].id, body=body, sources={}, revision=1)
        changed, again = await referencing_drafts(session, *args, None)
        assert again == first and changed.total == inventory.total
        assert changed.fingerprint != inventory.fingerprint


async def test_transport_rejects_rebound_reply():
    async def forged(request):
        return httpx.Response(
            200,
            json=dict(
                workdraft_id=str(uuid4()),
                draft_id=str(uuid4()),
                request_digest="a" * 64,
                result=None,
            ),
        )

    client = WorkshopEditorClient(
        BASE,
        AsyncMock(return_value="user"),
        "owner",
        transport=httpx.MockTransport(forged),
    )
    with pytest.raises(BadGatewayError):
        await client.request(uuid4(), uuid4(), {"action": "open"})


@pytest.mark.parametrize(
    "action,code",
    [
        ("approve_trial", "busy_before_acceptance"),
        ("approve_trial", "rate_limited"),
        ("save", "busy_before_acceptance"),
        ("adopt", "busy_before_acceptance"),
    ],
)
async def test_workshop_only_forwards_a_proven_pre_admission_trial_refusal(
    action, code
):
    from app.application.errors.exceptions import AppException

    calls = []

    def handle(request):
        calls.append(request.method)
        return httpx.Response(429, json={"code": code})

    client = WorkshopEditorClient(
        BASE,
        AsyncMock(return_value="test"),
        "actor",
        transport=httpx.MockTransport(handle),
    )
    with pytest.raises(AppException) as caught:
        await client._send("isolated", {"action": action})
    if action == "approve_trial" and code == "busy_before_acceptance":
        assert (caught.value.status_code, caught.value.code) == (429, code)
    else:
        assert isinstance(caught.value, BadGatewayError)
    assert calls == ["POST"]
