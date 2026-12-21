"""Contract and author-side tests; runtime doubles do not prove incubation."""

import asyncio
import copy
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from app.application.errors.exceptions import (
    BadGatewayError,
    ConcurrencyConflictError,
    NotFoundError,
)
from app.domain.knowbots.formal_method_admission import FreezeFormalMethod
from app.domain.knowbots.formal_method_execution import (
    DecideFormalExecution,
    ExecuteFormalMethod,
    FormalExecutionCase,
    FormalMethodExecutionRequest,
    FormalMethodExecutionResult,
    FormalTestSuiteDraft,
    ReviewFormalModels,
    TrialSelection,
    evaluate_assertions,
    fingerprint,
)
from app.infrastructure.repositories.knowbots import SqlKnowlabRepository
from tests.studio_fixtures import save_studio_method
from tests.test_formal_method_service import (
    OWNER,
    Repository,
    Runtime,
    draft,
    setup,
)
from tests.test_knowbot_repository_db import db as db


def suite():
    return {
        "suite_id": str(uuid4()),
        "version": 1,
        "cases": [
            {
                "case_id": "echo",
                "input": {"values": {"value": 3}},
                "repetitions": 1,
                "minimum_passes": 1,
                "expected": {
                    "outcome": "succeeded",
                    "assertions": [
                        {"kind": "equals", "pointer": "/result", "value": 3},
                    ],
                },
            }
        ],
    }


def execution():
    return {
        "suite": suite(),
        "runner": {
            "kind": "user",
            "environment_id": str(uuid4()),
            "workspace_root": "/allowed",
        },
        "budget": {"limit": "0", "currency": "CNY"},
        "timeout_seconds": 60,
        "max_wait_seconds": 60,
    }


def test_originals_are_per_run_and_never_part_of_the_reusable_suite():
    from app.domain.knowbots.formal_method_execution import FormalExecutionInput

    raw = execution()
    raw["suite"]["cases"][0]["repetitions"] = 2
    base = FormalExecutionInput.model_validate(raw).freeze()
    assert "originals" not in base.model_dump(mode="json")
    ref = dict(call_id=str(uuid4()), basis="a" * 64)
    one = dict(case_id="echo", repetition=1, files=[ref])
    two = dict(one, repetition=2, files=[dict(ref, call_id=str(uuid4()))])
    chosen = FormalExecutionInput.model_validate(
        dict(raw, originals=[one, two])
    ).freeze()
    assert chosen.suite == base.suite and chosen != base
    for invalid in [
        [one, one],
        [one, dict(one, repetition=2)],
        [dict(one, case_id="other")],
        [dict(one, repetition=3)],
        [dict(one, files=[dict(ref, path="unknown")])],
        [dict(one, files=[dict(ref, basis="no-proof")])],
    ]:
        with pytest.raises(ValueError):
            FormalExecutionInput.model_validate(dict(raw, originals=invalid))


class ExecutionRepository(Repository):
    def __init__(self):
        super().__init__()
        self.suites = {}
        self.bindings = {}

    async def formal_trial_binding(self, run_id):
        return self.bindings.get(run_id)

    async def bind_formal_trial(self, run_id, request_digest, suite_id, version):
        value = (request_digest, suite_id, version)
        if self.bindings.setdefault(run_id, value) != value:
            raise ConcurrencyConflictError("changed run", code="formal_run_conflict")

    async def formal_test_suite(self, owner, request_id, suite_id, version):
        value = self.suites.get((suite_id, version))
        return value[2] if value and value[:2] == (owner, request_id) else None

    async def freeze_formal_test_suite(self, owner, request_id, document):
        key = (UUID(document["suite_id"]), document["version"])
        record = (owner, request_id, document)
        if key in self.suites and self.suites[key] != record:
            raise ConcurrencyConflictError(
                "Immutable test suite", code="formal_suite_conflict"
            )
        self.suites[key] = record


class ExecutionRuntime(Runtime):
    def __init__(self):
        super().__init__()
        self.executions = {}
        self.submitted = {}

        self.account = uuid4()
        self.sandbox = uuid4()
        self.revision = 1
        self.calls = 0

    async def review_formal_models(self, runtime, request):
        digest = request.request.fingerprint()
        probe = request.request.execution.model_probe
        source = request.request.draft.source
        if not probe and not (source and source.is_instruction):
            return dict(
                request_digest=digest, rows=[], approval=None, issues=[], maximum=None
            )
        option = dict(
            credential_id=self.account,
            provider="local",
            model="test",
            revision=self.revision,
            connection_name="Only me",
            maximum=None if probe else "0.01",
            currency="CNY",
            destination="https://fixture.invalid",
            price_as_of=None,
            family=None,
        )
        role = dict(role_version="1", source="default")
        return dict(
            request_digest=digest,
            rows=[
                dict(
                    role="executor",
                    **role,
                    options=[option],
                    selected=option,
                    inherited=option,
                    inherited_source="default",
                    issue=None,
                )
            ],
            approval=dict(
                basis=fingerprint([digest, str(self.account), self.revision]),
                sandbox_id=self.sandbox,
                roles={"executor": dict(**option, **role, policy=fingerprint("test"))},
            ),
            issues=[],
            maximum=option["maximum"],
        )

    async def submit_formal_method_execution(self, runtime, request):
        self.calls += 1
        previous = self.submitted.get(request.run_id)
        if previous is not None:
            assert previous == request
        self.submitted[request.run_id] = request
        admission = await self.submit_formal_method_validation(
            runtime, request.admission_request()
        )
        return self.executions.setdefault(
            request.run_id,
            {
                "contract": request.contract,
                "run_id": str(request.run_id),
                "request_id": str(request.request_id),
                "method_id": str(request.method_id),
                "request_digest": request.fingerprint(),
                **(
                    {"models": request.execution.models.model_dump(mode="json")}
                    if request.execution.models
                    else {}
                ),
                "suite": request.execution.suite.reference().model_dump(mode="json"),
                "status": "pending",
                "admission": admission,
                "cases": [],
                "spent": "0",
                "currency": "CNY",
                "actions": [],
            },
        )

    async def formal_method_execution(self, runtime, owner, run_id):
        return self.executions[UUID(run_id)]

    async def cancel_formal_method_execution(self, runtime, owner, run_id):
        result = self.executions[UUID(run_id)]
        result["status"] = "cancelled"
        result["admission"]["status"] = "cancelled"
        return result


async def prepared(repo=None, runtime=None, *, caller="host", carrier="mcp"):
    repo = repo or ExecutionRepository()
    runtime = runtime or ExecutionRuntime()
    _, _, service, mid, intake = await setup(repo, runtime)
    body = draft().model_dump(mode="json", by_alias=True)
    body["allowed_callers"] = [caller]
    body["definition"]["procedure"]["implementation"]["kind"] = carrier
    if carrier == "skill_instruction":
        body["definition"]["procedure"]["ai_role"] = "executor"
        body["definition"]["procedure"]["max_model_turns"] = 1
    body["source"].update(kind=carrier, asset_id=str(uuid4()), asset_revision=1)
    if carrier == "registered_script":
        source_id = str(uuid4())
        body["source"].update(source=source_id, asset_id=None, asset_revision=None)
        procedure = body["definition"]["procedure"]
        procedure["implementation"]["source"] = source_id
        procedure.update(
            ai_role="executor",
            max_model_turns=1,
            program_extraction={"anchors": {"value": "数量"}},
        )
    await save_studio_method(repo, OWNER, str(intake.request_id), mid, 1, body)
    spec = execution()
    if carrier == "registered_script":
        spec["suite"]["cases"][0]["input"] = {
            "values": {},
            "program_excerpt": {"reference": "receipt", "text": "数量：3"},
        }
        spec["model_probe"] = {"max_turns": 1, "max_method_calls": 1}
    if caller == "model":
        spec["suite"]["cases"][0]["caller"] = "model"
        spec["suite"]["cases"][0]["input"]["model_prompt"] = (
            "Call the candidate with the supplied values."
        )
        spec["model_probe"] = {"max_turns": 1, "max_method_calls": 1}
    command = ExecuteFormalMethod.model_validate(
        {
            "request_id": str(intake.request_id),
            "revision": 2,
            "run_id": str(uuid4()),
            "execution": spec,
        }
    )
    if caller == "model" or carrier in ("skill_instruction", "registered_script"):
        command = await reviewed(service, mid, command)
    return repo, runtime, service, mid, command


async def reviewed(service, mid, command):
    body = ReviewFormalModels.model_validate(
        {**command.model_dump(exclude={"selection"}), "choices": {}}
    )
    preview = await service.preview_models(OWNER, str(mid), body)
    selection = TrialSelection(basis=preview["approval"]["basis"], choices={})
    return command.model_copy(update={"selection": selection})


@pytest.mark.asyncio
async def test_model_confirmation_freezes_only_the_run_and_recovers_without_dispatch():
    repo, runtime, service, mid, command = await prepared(caller="model")
    assert not repo.bindings and not repo.suites and not runtime.calls
    runtime.revision += 1
    for proposal in (command, command.model_copy(update={"selection": None})):
        with pytest.raises(ConcurrencyConflictError):
            await service.execute(OWNER, str(mid), proposal)
    assert not repo.bindings and not repo.suites and not runtime.calls
    current = await reviewed(service, mid, command)
    original = await service.execute(OWNER, str(mid), current)
    assert original["models"]["roles"]["executor"]["revision"] == 2
    runtime.revision += 1
    assert await service.execute(OWNER, str(mid), current) == original
    assert runtime.calls == 1
    assert all("credential_id" not in str(suite) for suite in repo.suites.values())


@pytest.mark.asyncio
async def test_host_program_requires_exact_approved_excerpt_and_one_executor_turn():
    repo, runtime = ExecutionRepository(), ExecutionRuntime()
    _, _, service, mid, command = await prepared(
        repo, runtime, carrier="registered_script"
    )
    assert not repo.bindings and not runtime.calls
    with pytest.raises(ConcurrencyConflictError):
        await service.execute(
            OWNER, str(mid), command.model_copy(update={"selection": None})
        )
    original = await service.execute(OWNER, str(mid), command)
    assert await service.execute(OWNER, str(mid), command) == original
    assert runtime.calls == 1
    proposal = runtime.submitted[command.run_id]
    assert proposal.draft.allowed_callers == ("host",)
    assert proposal.execution.suite.cases[0].uses_probe
    assert proposal.execution.suite.cases[0].input.values == {}
    assert proposal.execution.models is not None
    payload = proposal.model_dump(mode="json", by_alias=True)
    for patch in (
        {"max_model_turns": 0, "ai_role": "not_required"},
        {"max_model_turns": 2},
        {"program_extraction": {"anchors": {"unknown": "数量"}}},
        {"program_extraction": {"anchors": {"value": "  "}}},
        {"program_extraction": {"anchors": {"value": "字段:值"}}},
        {"program_extraction": None},
    ):
        altered = copy.deepcopy(payload)
        altered["draft"]["definition"]["procedure"].update(patch)
        with pytest.raises(ValidationError):
            FormalMethodExecutionRequest.model_validate(altered)
    payload["draft"]["allowed_callers"] = ["model"]
    with pytest.raises(ValidationError, match="Only the host"):
        FormalMethodExecutionRequest.model_validate(payload)


@pytest.mark.asyncio
async def test_failed_extraction_costs_cannot_be_reassigned_or_count_as_a_pass():
    _, runtime, service, mid, command = await prepared(carrier="registered_script")
    await service.execute(OWNER, str(mid), command)
    report = runtime.executions[command.run_id]
    report["admission"]["status"] = "failed"
    report.update(
        status="failed",
        cases=[
            dict(
                case_id=command.execution.suite.cases[0].case_id,
                repetition=1,
                task_id=str(uuid4()),
                attempt_id=str(uuid4()),
                call_id=None,
                outcome="failed",
                status="failed",
                detail="No script started",
                rejection_code=None,
                assertions=[],
            )
        ],
        spent="0.000012",
        program_charges=dict(program="0", model="0.000012", pending=True),
    )

    async def read():
        return await service.execution(
            OWNER, str(mid), str(command.request_id), str(command.run_id)
        )

    assert await read() == report
    assert not report["admission"]["receipt"]
    for invalid in (
        dict(program="0.000012", model="0", pending=True),
        dict(program="0", model="0.000011999999999999999999999", pending=True),
        dict(program=None, model=None, pending=False),
        dict(program=None, model="0.000012", pending=True),
        dict(program="0", model="0.000012"),
    ):
        report["program_charges"] = invalid
        with pytest.raises(BadGatewayError):
            await read()
    assert runtime.calls == 1


@pytest.mark.asyncio
async def test_script_execution_request_is_host_only():
    _, runtime, service, mid, command = await prepared(carrier="skill_script")
    await service.execute(OWNER, str(mid), command)
    payload = runtime.submitted[command.run_id].model_dump(mode="json", by_alias=True)
    assert payload["draft"]["source"]["kind"] == "skill_script"
    _, runtime, service, mid, command = await prepared(caller="model")
    await service.execute(OWNER, str(mid), command)
    payload = runtime.submitted[command.run_id].model_dump(mode="json", by_alias=True)
    payload["draft"]["source"]["kind"] = "skill_script"
    payload["draft"]["definition"]["procedure"]["implementation"]["kind"] = (
        "skill_script"
    )
    with pytest.raises(ValidationError, match="host-only"):
        FormalMethodExecutionRequest.model_validate(payload)


@pytest.mark.asyncio
async def test_instruction_execution_requires_exactly_one_host_inference():
    _, runtime, service, mid, command = await prepared(carrier="skill_instruction")
    await service.execute(OWNER, str(mid), command)
    payload = runtime.submitted[command.run_id].model_dump(mode="json", by_alias=True)
    for turns in (0, 2):
        payload["draft"]["definition"]["procedure"]["ai_role"] = (
            "executor" if (turns) else "not_required"
        )
        payload["draft"]["definition"]["procedure"]["max_model_turns"] = turns
        with pytest.raises(ValidationError, match="single-turn|bounded model turns"):
            FormalMethodExecutionRequest.model_validate(payload)


@pytest.mark.asyncio
async def test_conditional_promises_require_bound_inputs_and_output_assertions():
    _, runtime, service, mid, command = await prepared()
    await service.execute(OWNER, str(mid), command)
    original = runtime.submitted[command.run_id]
    payload = original.model_dump(mode="json", by_alias=True)
    declaration = payload["draft"]["definition"]["capability_declaration"]
    declaration["conditions"] = {
        "value": {"when": "An observation is available", "input_slots": ["value"]}
    }
    suite = payload["execution"]["suite"]
    suite.pop("digest")
    case = suite["cases"][0]

    def check():
        payload["execution"]["suite"] = (
            FormalTestSuiteDraft.model_validate(suite).freeze().model_dump(mode="json")
        )
        return FormalMethodExecutionRequest.model_validate(payload)

    with pytest.raises(ValidationError, match="covering every promise"):
        check()
    case["covers_promises"] = ["value"]
    request = check()
    assert (
        request.execution.suite.cases[0].execution_input()
        == original.execution.suite.cases[0].execution_input()
    )
    assert request.draft.definition.digest() != original.draft.definition.digest()
    with pytest.raises(ValidationError, match="unknown delivery promise"):
        case["covers_promises"] = ["other"]
        check()
    case["covers_promises"] = ["value"]
    with pytest.raises(ValidationError, match="public input slots"):
        declaration["conditions"]["value"]["input_slots"] = ["absent"]
        check()
    declaration["conditions"]["value"]["input_slots"] = ["value"]
    with pytest.raises(ValidationError, match="lacks the inputs"):
        case["input"]["values"].clear()
        check()
    case["input"]["values"]["value"] = 3
    with pytest.raises(ValidationError, match="every promised output"):
        case["expected"]["assertions"][0]["pointer"] = "/unrelated"
        check()


def test_suite_digest_and_case_thresholds_are_independent_of_method():
    source = suite()
    frozen = FormalTestSuiteDraft.model_validate(source).freeze()
    assert frozen.digest == frozen.content_digest()
    changed = copy.deepcopy(source)
    changed["cases"][0]["input"]["values"]["value"] = 4
    assert FormalTestSuiteDraft.model_validate(changed).freeze().digest != frozen.digest
    for mutation in (
        {"minimum_passes": 2},
        {"repetitions": True},
        {
            "expected": {
                "outcome": "rejected",
                "rejection_code": "approval_denied",
                "assertions": [],
            }
        },
    ):
        changed = copy.deepcopy(source)
        changed["cases"][0].update(mutation)
        with pytest.raises(ValidationError):
            FormalTestSuiteDraft.model_validate(changed).freeze()


def test_assertions_use_exact_json_and_never_become_execution_input():
    case = FormalExecutionCase.model_validate(
        {
            **suite()["cases"][0],
            "expected": {
                "outcome": "succeeded",
                "assertions": [
                    {"kind": "equals", "pointer": "/number", "value": True},
                    {
                        "kind": "approx",
                        "pointer": "/boolean",
                        "value": 1,
                        "absolute_tolerance": 0,
                    },
                    {"kind": "contains", "pointer": "/a~1b/~0/0", "value": "safe"},
                    {"kind": "equals", "pointer": "/missing", "value": None},
                ],
            },
        }
    )
    result = evaluate_assertions(
        case, {"number": 1, "boolean": True, "a/b": {"~": ["safe"]}}
    )
    assert [r.passed for r in result] == [False, False, True, False]
    assert case.execution_input() == {"values": {"value": 3}}
    assert "expected" not in case.execution_input()
    with pytest.raises(ValidationError):
        FormalExecutionCase.model_validate(
            {**case.model_dump(), "input": {"values": {"bad": float("nan")}}}
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", ["host", "model"])
async def test_execute_freezes_suite_before_runtime_and_recovers_without_model_key(
    caller,
):
    repo, runtime, service, mid, command = await prepared(caller=caller)
    pending = await service.execute(OWNER, str(mid), command)
    assert pending["status"] == "pending"
    payload = runtime.submitted[command.run_id]
    assert payload.runner == payload.execution.runner
    assert payload.admission_request().draft == payload.draft
    assert payload.execution.suite.cases[0].caller == caller
    assert "manifest" not in payload.model_dump()
    assert "runner" not in payload.model_dump()
    assert (
        FormalMethodExecutionRequest.model_validate_json(
            payload.model_dump_json(by_alias=True)
        )
        == payload
    )
    assert await service.execute(OWNER, str(mid), command) == pending
    full = await service.test_suite(
        OWNER, str(command.request_id), str(command.execution.suite.suite_id), 1
    )
    assert full["digest"] == payload.execution.suite.digest
    with pytest.raises(NotFoundError):
        await service.test_suite("other", str(command.request_id), full["suite_id"], 1)
    with pytest.raises(BadGatewayError):
        await service.cancel_execution(
            OWNER, str(uuid4()), str(command.request_id), str(command.run_id)
        )
    assert runtime.executions[command.run_id]["status"] == "pending"
    assert (
        await service.cancel_execution(
            OWNER, str(mid), str(command.request_id), str(command.run_id)
        )
    )["status"] == "cancelled"


@pytest.mark.asyncio
async def test_only_author_can_answer_the_live_offered_business_request(monkeypatch):
    _, runtime, service, mid, command = await prepared()
    await service.execute(OWNER, str(mid), command)
    result = runtime.executions[command.run_id]
    call = str(uuid4())
    identity = dict(
        case_id="echo",
        repetition=1,
        approval_kind="business",
        interaction_id=str(uuid4()),
        target_state_version=3,
        token="same-action",
        subject_digest="d" * 64,
    )
    action = dict(
        **identity,
        call_id=call,
        decisions=["decline"],
        title="Fixture",
        question="Proceed?",
        subject={"approval_kind": "business", "capability_call_id": call},
        expires_at="2099-01-01T00:00:00Z",
    )
    result.update(
        status="waiting",
        actions=[action],
        cases=[
            dict(
                case_id="echo",
                repetition=1,
                call_id=call,
                status="waiting",
                outcome="pending",
                task_id=str(uuid4()),
                attempt_id=str(uuid4()),
                rejection_code=None,
                assertions=[],
                detail="waiting",
            )
        ],
    )
    sent = []

    async def decide(runtime_name, run_id, call_id, decision):
        sent.append((run_id, call_id, decision))
        result["actions"] = []
        return result

    monkeypatch.setattr(
        runtime, "decide_formal_method_execution", decide, raising=False
    )

    async def reply(owner=OWNER, /, **override):
        value = {
            **identity,
            "request_id": command.request_id,
            "decision": "decline",
            **override,
        }
        return await service.decide_execution(
            owner,
            str(mid),
            str(command.run_id),
            call,
            DecideFormalExecution.model_validate(value),
        )

    with pytest.raises(NotFoundError):
        await reply("other")
    with pytest.raises(ValidationError):
        await reply(approval_kind="codex")
    for change in (
        dict(decision="accept"),
        dict(interaction_id=uuid4()),
        dict(target_state_version=4),
        dict(case_id="other"),
        dict(token="other"),
        dict(subject_digest="e" * 64),
    ):
        with pytest.raises(ConcurrencyConflictError):
            await reply(**change)
    action["expires_at"] = "2000-01-01T00:00:00Z"
    with pytest.raises(ConcurrencyConflictError):
        await reply()
    assert sent == []
    action["expires_at"] = "2099-01-01T00:00:00Z"
    await reply()
    with pytest.raises(ConcurrencyConflictError):
        await reply()
    assert len(sent) == 1
    assert sent[0][2].owner_subject == OWNER and sent[0][2].decision == "decline"


@pytest.mark.asyncio
async def test_same_suite_version_cannot_silently_replace_expected_answers():
    _, runtime, service, mid, command = await prepared()
    await service.execute(OWNER, str(mid), command)
    changed = command.model_dump(mode="json")
    changed["run_id"] = str(uuid4())
    changed["execution"]["suite"]["cases"][0]["expected"]["assertions"][0]["value"] = 9
    with pytest.raises(ConcurrencyConflictError):
        await service.execute(
            OWNER, str(mid), ExecuteFormalMethod.model_validate(changed)
        )
    assert len(runtime.submitted) == 1


def complete_trial(runtime, command, *, business):
    payload = runtime.submitted[command.run_id]
    receipt = runtime.complete(command.run_id, business=business)
    receipt["execution"] = {
        "contract": payload.contract,
        "request_digest": payload.fingerprint(),
        "suite_id": str(payload.execution.suite.suite_id),
        "suite_version": 1,
        "suite_digest": payload.execution.suite.digest,
        "evidence_digest": "sha256:" + "e" * 64,
    }
    report = runtime.executions[command.run_id]
    report.update(
        status="passed",
        admission=runtime.validation_results[command.run_id],
        cases=[
            {
                "case_id": "echo",
                "repetition": 1,
                "status": "passed",
                "outcome": "succeeded",
                "rejection_code": None,
                "task_id": str(uuid4()),
                "attempt_id": str(uuid4()),
                "call_id": str(uuid4()),
                "assertions": [{"index": 0, "passed": True, "detail": "matched"}],
                "detail": "",
            }
        ],
    )
    FormalMethodExecutionResult.model_validate(report)
    return receipt, report


@pytest.mark.asyncio
async def test_completed_execution_reference_is_preserved_by_freeze_and_checked():
    # Test double checks only provider binding; real execution is tested in KB.
    _, runtime, service, mid, command = await prepared()
    await service.execute(OWNER, str(mid), command)
    receipt, report = complete_trial(runtime, command, business=False)
    for outcome in ("unknown", "cancelled"):
        corrupt = copy.deepcopy(report)
        corrupt["cases"][0]["outcome"] = outcome
        with pytest.raises(ValidationError):
            FormalMethodExecutionResult.model_validate(corrupt)
    frozen = await service.freeze(
        OWNER,
        str(mid),
        1,
        FreezeFormalMethod(
            request_id=command.request_id,
            revision=2,
            run_id=command.run_id,
            visibility="private",
        ),
    )
    assert frozen.provenance["validation"]["execution"] == receipt["execution"]
    assert frozen.provenance["validation"]["uncovered"]
    report["suite"]["digest"] = "sha256:" + "f" * 64
    with pytest.raises(BadGatewayError):
        await service.execution(
            OWNER, str(mid), str(command.request_id), str(command.run_id)
        )


@pytest.mark.asyncio
async def test_execution_outbound_paths_and_schema_aliases():
    import json

    import httpx

    from app.domain.knowbots.formal_method_execution import FormalExecutionDecision
    from app.infrastructure.external.knowbot_clients import RuntimeTestClients
    from tests.test_knowbot_clients import KNOWBENCH, FakeOidc

    _, runtime, service, mid, command = await prepared()
    await service.execute(OWNER, str(mid), command)
    payload = runtime.submitted[command.run_id]
    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(200, json={})

    client = RuntimeTestClients(
        KNOWBENCH, oidc_client=FakeOidc(), transport=httpx.MockTransport(handle)
    )
    await client.submit_formal_method_execution("knowbench", payload)
    await client.formal_method_execution("knowbench", OWNER, str(command.run_id))
    await client.cancel_formal_method_execution("knowbench", OWNER, str(command.run_id))
    await client.decide_formal_method_execution(
        "knowbench",
        str(command.run_id),
        str(uuid4()),
        FormalExecutionDecision(
            approval_kind="business",
            interaction_id=uuid4(),
            target_state_version=1,
            owner_subject=OWNER,
            case_id="echo",
            repetition=1,
            token="test-token",
            subject_digest="d" * 64,
            decision="decline",
        ),
    )
    posted = json.loads(seen[0].content)
    assert "schema" in posted["draft"]["definition"]["procedure"]["inputs"]["value"]
    assert "schema_" not in seen[0].content.decode()
    assert FormalMethodExecutionRequest.model_validate(posted) == payload
    assert [r.method for r in seen] == ["POST", "GET", "POST", "POST"]
    assert seen[2].url.path.endswith("/cancel")
    assert seen[2].url.params["owner_subject"] == OWNER
    assert "/actions/" in str(seen[3].url)
    assert json.loads(seen[3].content)["owner_subject"] == OWNER


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", ["host", "model"])
async def test_postgres_suite_concurrent_freeze_and_new_version(db, caller):
    from typing import cast

    from app.application.ports.knowbots import RuntimeTestClient

    runtime = cast(RuntimeTestClient, ExecutionRuntime())
    async with db() as session:
        _, _, _, mid, command = await prepared(
            SqlKnowlabRepository(session), runtime, caller=caller
        )

    async def execute_once(value):
        from app.application.services.formal_methods import FormalMethodService

        async with db() as session:
            return await FormalMethodService(
                SqlKnowlabRepository(session), runtime
            ).execute(OWNER, str(mid), value)

    first, retry = await asyncio.gather(execute_once(command), execute_once(command))
    assert first == retry
    changed = command.model_dump(mode="json")
    changed["run_id"] = str(uuid4())
    changed["execution"]["suite"]["cases"][0]["input"]["values"]["value"] = 5
    with pytest.raises(ConcurrencyConflictError):
        await execute_once(ExecuteFormalMethod.model_validate(changed))
    changed["execution"]["suite"]["version"] = 2
    next_command = ExecuteFormalMethod.model_validate(changed)
    if caller == "model":
        async with db() as session:
            from app.application.services.formal_methods import FormalMethodService

            next_command = await reviewed(
                FormalMethodService(SqlKnowlabRepository(session), runtime),
                mid,
                next_command,
            )
    newer = await execute_once(next_command)
    assert newer["suite"]["digest"] != first["suite"]["digest"]
    async with db() as session:
        repo = SqlKnowlabRepository(session)
        assert (
            await repo.formal_test_suite(
                "other", command.request_id, command.execution.suite.suite_id, 1
            )
            is None
        )
        old = await repo.formal_test_suite(
            OWNER, command.request_id, command.execution.suite.suite_id, 1
        )
        assert old is not None
        assert old["cases"][0]["input"]["values"]["value"] == 3
        assert old["cases"][0].get("caller", "host") == caller
        assert ("model_prompt" in old["cases"][0]["input"]) == (caller == "model")


def test_directed_review_uses_exact_received_values_and_scopes_every_check():
    from app.domain.knowbots.formal_method_execution import (
        BranchDelivery,
        ReviewCriteria,
        fingerprint,
    )

    outputs = {"result": {"n": 3, "flags": ["ready"]}, "notes": "private"}
    receipt = BranchDelivery.model_validate(
        {
            "request_id": uuid4(),
            "run_id": uuid4(),
            "method_id": uuid4(),
            "case_id": "example",
            "step": "source",
            "repetition": 1,
            "scope_digest": fingerprint("case"),
            "received_at": "2026-11-21T10:00:00Z",
            "artifact": {
                "id": uuid4(),
                "digest": "a" * 64,
                "version": 3,
                "content_digest": fingerprint(outputs),
                "output_names": sorted(outputs),
            },
            "outputs": outputs,
        }
    )
    rules = [
        {
            "kind": "approx",
            "pointer": "/result/n",
            "value": 3.1,
            "absolute_tolerance": 0.2,
        },
        {"kind": "contains", "pointer": "/result/flags/0", "value": "ready"},
    ]
    spec = {
        "outputs": ["result"],
        "assertions": rules,
        "reviewer": "different_model_family",
    }

    def prepare(**changes):
        return receipt.prepare_review(
            ReviewCriteria.model_validate({**spec, **changes})
        )

    passed = prepare()
    assert passed.status == "awaiting_isolation"
    assert passed.handoff == {"result": fingerprint(outputs["result"])}
    assert passed.digest != prepare(reviewer="isolated_reviewer").digest
    comparison = {"assessment_output": "notes", "max_reworks": 2}
    strict = prepare(comparison=comparison)
    assert strict.digest != passed.digest
    assert passed.deferred is None and strict.deferred is not None
    assert strict.handoff == passed.handoff
    assert strict.deferred.assessment_digest == fingerprint(outputs["notes"])
    assert strict.deferred.opens_after == "independent_findings_sealed"
    assert strict.digest != prepare(comparison={**comparison, "max_reworks": 0}).digest
    for invalid in [
        {"assessment_output": "result"},
        {"assessment_output": "absent"},
        {"max_reworks": 3},
    ]:
        with pytest.raises(ValueError):
            prepare(comparison={**comparison, **invalid})
    failed_strict = prepare(
        comparison=comparison,
        assertions=[{"kind": "equals", "pointer": "/result/n", "value": 0}],
    )
    assert not failed_strict.handoff and failed_strict.deferred is None
    stored_strict = {**receipt.model_dump(), "review": strict.model_dump()}
    stored_strict["review"]["deferred"]["assessment_digest"] = fingerprint("another")
    with pytest.raises(ValueError):
        BranchDelivery.model_validate(stored_strict)
    for pointer, value in [("/result/flags/1", None), ("/result/n", True)]:
        failed = prepare(
            assertions=[{"kind": "equals", "pointer": pointer, "value": value}]
        )
        assert failed.status == "v0_failed" and failed.handoff == {}
    for changes in [
        {"outputs": ["result", "notes"]},
        {"outputs": ["result", "result"]},
        {"assertions": []},
        {"assertions": [dict(rules[0], pointer="")]},
        {"assertions": [dict(rules[0], pointer="/notes")]},
    ]:
        with pytest.raises(ValueError):
            prepare(**changes)
    stored = {**receipt.model_dump(), "review": passed.model_dump()}
    assert BranchDelivery.model_validate(stored).review == passed
    stored["review"]["handoff"]["notes"] = fingerprint(outputs["notes"])
    with pytest.raises(ValidationError):
        BranchDelivery.model_validate(stored)


async def test_each_unconditional_promise_needs_its_own_passing_example():
    _, runtime, service, mid, command = await prepared()
    await service.execute(OWNER, str(mid), command)
    data = runtime.submitted[command.run_id].model_dump(mode="json", by_alias=True)
    definition = data["draft"]["definition"]
    definition["capability_declaration"]["promises"]["evidence"] = "交回原行依据"
    definition["procedure"]["outputs"]["row"] = definition["procedure"]["outputs"][
        "result"
    ]
    definition["how_to_validate"].append(
        {
            **definition["how_to_validate"][0],
            "promise_id": "evidence",
            "outputs": ["row"],
        }
    )
    suite = data["execution"]["suite"]
    suite.pop("digest")
    first = suite["cases"][0]
    first["covers_promises"] = ["value"]
    second = copy.deepcopy(first)
    second.update(case_id="check_row", covers_promises=["evidence"])
    second["expected"]["assertions"][0]["pointer"] = "/row"
    suite["cases"].append(second)
    data["execution"]["suite"] = (
        FormalTestSuiteDraft.model_validate(suite).freeze().model_dump(mode="json")
    )
    request = FormalMethodExecutionRequest.model_validate(data)
    assert request.uncovered_promises({"echo"}) == {"evidence"}
    assert not request.uncovered_promises({"echo", "check_row"})


def test_adjacent_long_integers_do_not_pass_zero_tolerance():
    from app.domain.knowbots.formal_method_execution import (
        ApproxAssertion,
        check_output_assertions,
    )

    for n in (2**53, 2**53 + 1, 10**350):
        for tolerance in (0, 1):
            rule = ApproxAssertion(
                kind="approx", pointer="/n", value=n, absolute_tolerance=tolerance
            )
            for delta in (-1, 0, 1):
                result = check_output_assertions((rule,), {"n": n + delta})
                assert result[0].passed == (abs(delta) <= tolerance)


def test_case_and_suite_limits_use_compact_utf8_payloads():
    base = suite()
    case = base["cases"][0]
    case["input"]["values"] = {"a": [1] * 22000}
    assert FormalTestSuiteDraft.model_validate(base).freeze()
    for count in (10, 20):
        base["cases"] = [
            {**case, "case_id": f"c{n}", "input": {"values": {"a": "甲" * 19000}}}
            for n in range(count)
        ]
        if count == 10:
            assert FormalTestSuiteDraft.model_validate(base).freeze()
        else:
            with pytest.raises(ValidationError, match="1000000"):
                FormalTestSuiteDraft.model_validate(base).freeze()


@pytest.mark.parametrize(
    "assertions",
    [
        [],
        [{"index": 0, "passed": False, "detail": "different value"}],
        [{"index": 1, "passed": True, "detail": "unrequested assertion"}],
    ],
)
async def test_freeze_requires_evidence_for_the_frozen_assertion(assertions):
    _, runtime, service, method, command = await prepared()
    await service.execute(OWNER, str(method), command)
    _, report = complete_trial(runtime, command, business=False)
    report["cases"][0]["assertions"] = assertions
    with pytest.raises(BadGatewayError):
        await service.freeze(
            OWNER,
            str(method),
            1,
            FreezeFormalMethod(
                request_id=command.request_id,
                revision=2,
                run_id=command.run_id,
                visibility="private",
            ),
        )


async def test_poll_binds_suite_to_the_requested_run():
    from uuid import uuid4

    from app.domain.knowbots.formal_method_execution import ExecuteFormalMethod

    _, runtime, service, method, first = await prepared()
    await service.execute(OWNER, str(method), first)
    updated = first.model_dump(mode="json")
    updated["run_id"] = str(uuid4())
    updated["execution"]["suite"]["version"] += 1
    updated["execution"]["suite"]["cases"][0]["input"]["values"]["value"] = 9
    second = ExecuteFormalMethod.model_validate(updated)
    reply = await service.execute(OWNER, str(method), second)
    runtime.executions[first.run_id]["suite"] = reply["suite"]
    with pytest.raises(BadGatewayError):
        await service.execution(
            OWNER, str(method), str(first.request_id), str(first.run_id)
        )
