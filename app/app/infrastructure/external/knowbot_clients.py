"""knowlab 的外部调用（SDD 0027）：调运行方跑测试、交运行方跑孵化的一轮、交付与停用
knowmart 里的专家。

运行方是「登记」出来的：本应用 service_clients 里每个 relation=testrun 的目标就是一个运
行方，部署生成对应的环境变量（见 service_client.py）。现在只有 knowbench；加运行方只加
配置。孵化（专家孵化方案第 8.2 节）只交 knowbench，关系 incubate（scope
`knowbench:incubate`，环境变量 `KNOWBENCH_INCUBATE_SERVICE_*`，入口同测试的
`KNOWBENCH_INTERNAL_URL`）。
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote, urlencode
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from app.application.errors.exceptions import (
    BadGatewayError,
    BadRequestError,
    ConcurrencyConflictError,
    ServiceUnavailableError,
)
from app.domain.classification import Filter
from app.domain.knowbots.formal_method_admission import (
    FormalMethodSource,
    OperationInterface,
)
from app.domain.knowbots.incubation import IncubationRequestV1, IncubationResultV1
from app.domain.knowbots.managed_capabilities_generated import (
    ProgramInterface,
    SampleComparison,
    SampleQuery,
)
from app.domain.knowbots.manual_release import manifest_digest
from app.domain.knowbots.test_execution import TestExecutionV1
from app.domain.knowbots.test_run import (
    AnswersV1,
    AnyRunRequest,
    CaseOutputsV1,
    RunResultV1,
    TrialPermission,
    TrialPermissionDecision,
)
from app.infrastructure.external.service_client import ServiceClient, service_relation

RUNTIME = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
TEST_RUNS = "/test-runs"  # 接在运行方入口 /api/internal/v1/knowbot-runtime 后面
USERS = "/users"  # 同上：用户接入过的电脑、模型 key 填了没有
INCUBATIONS = "/incubations"  # 同上：孵化的一轮
INCUBATOR = "knowbench"


def registered_runtimes(environ: Mapping[str, str] | None = None) -> frozenset[str]:
    """环境里配全了 testrun 关系的目标。"""
    env = os.environ if environ is None else environ
    found = set()
    for key in env:
        if key.endswith("_TESTRUN_SERVICE_CLIENT_ID"):
            name = key[: -len("_TESTRUN_SERVICE_CLIENT_ID")].lower().replace("_", "-")
            if RUNTIME.fullmatch(name) and service_relation(name, "testrun", env):
                found.add(name)
    return frozenset(found)


def _result(body: Any) -> RunResultV1:
    try:
        return RunResultV1.model_validate(body)
    except ValueError as exc:
        raise BadGatewayError(
            "The runtime answered outside knowbot-test-run/v1",
            code="test_run_contract_invalid",
        ) from exc


class RuntimeTestClients:
    def __init__(self, environ: Mapping[str, str] | None = None, **client_options: Any):
        self._environ = environ
        self._options = client_options
        self._clients: dict[str, ServiceClient] = {}

    def registered(self) -> frozenset[str]:
        return registered_runtimes(self._environ)

    def _client(self, runtime: str) -> ServiceClient:
        if runtime not in self._clients:
            relation = service_relation(runtime, "testrun", self._environ)
            if relation is None:
                raise BadRequestError(
                    "This runtime is not registered", code="runtime_not_registered"
                )
            self._clients[runtime] = ServiceClient(relation, **self._options)
        return self._clients[runtime]

    async def start(self, runtime: str, request: AnyRunRequest) -> RunResultV1:
        status, body = await self._client(runtime).request(
            "POST", TEST_RUNS, json=request.model_dump(mode="json")
        )
        result = _result(body)
        if result.run_id != request.run_id:
            raise BadGatewayError(
                "The runtime answered another run", code="run_mismatch"
            )
        return result

    async def execution(
        self, runtime: str, run_id: str, owner_subject: str, case_id: str | None
    ) -> dict[str, Any]:
        params = {"owner_subject": owner_subject}
        if case_id is not None:
            params["case_id"] = case_id
        status, body = await self._client(runtime).request(
            "GET",
            f"{TEST_RUNS}/{quote(run_id, safe='')}/execution?{urlencode(params)}",
            accept=(404,),
        )
        if status == 404:
            raise ServiceUnavailableError(
                "The test process is not available", code="test_execution_unavailable"
            )
        try:
            view = TestExecutionV1.model_validate(body)
            if view.run_id != run_id or (
                case_id is not None
                and any(item.case_id != case_id for item in view.cases)
            ):
                raise ValueError("different test run or case")
            return view.model_dump(mode="json")
        except ValueError as exc:
            raise BadGatewayError(
                "Invalid test execution projection", code="test_execution_invalid"
            ) from exc

    async def status(self, runtime: str, run_id: str) -> RunResultV1:
        _, body = await self._client(runtime).request(
            "GET", f"{TEST_RUNS}/{quote(run_id, safe='')}"
        )
        return _result(body)

    async def cancel(self, runtime: str, run_id: str) -> RunResultV1:
        """停下这次测试（作者撤回交付、审成不过时停平台重跑）。"""
        _, body = await self._client(runtime).request(
            "POST", f"{TEST_RUNS}/{quote(run_id, safe='')}/cancel"
        )
        return _result(body)

    async def permission(
        self,
        runtime: str,
        run_id: str,
        iid: str,
        owner: str,
        decision: TrialPermissionDecision | None = None,
    ) -> TrialPermission:
        path = f"{TEST_RUNS}/{quote(run_id, safe='')}/permissions/{quote(iid, safe='')}"
        if decision is None:
            _, body = await self._client(runtime).request(
                "GET", path + "?" + urlencode({"owner_subject": owner})
            )
        else:
            _, body = await self._client(runtime).request(
                "POST", path, json=decision.model_dump(mode="json")
            )
        try:
            result = TrialPermission.model_validate(body)
        except ValueError as exc:
            raise BadGatewayError(
                "Invalid permission", code="permission_invalid"
            ) from exc
        if result.run_id != run_id or str(result.interaction_id) != iid:
            raise BadGatewayError(
                "Permission belongs to another request", code="run_mismatch"
            )
        return result

    async def answer(
        self, runtime: str, run_id: str, answers: AnswersV1
    ) -> RunResultV1:
        _, body = await self._client(runtime).request(
            "POST",
            f"{TEST_RUNS}/{quote(run_id, safe='')}/answers",
            json=answers.model_dump(mode="json", exclude_none=True),
        )
        result = _result(body)
        if result.run_id != run_id:
            raise BadGatewayError(
                "The runtime answered another run", code="run_mismatch"
            )
        return result

    async def computers(self, runtime: str, subject: str) -> list[dict[str, Any]]:
        """用户接入过的电脑（SDD 0046 第三节「怎么选电脑」）。"""
        _, body = await self._client(runtime).request(
            "GET", f"{USERS}/{quote(subject, safe='')}/computers"
        )
        found = body.get("computers") if isinstance(body, dict) else None
        return [c for c in found or [] if isinstance(c, dict)]

    async def browse_directory(self, runtime, subject, scene, query):
        _, body = await self._client(runtime).request(
            "POST",
            f"{USERS}/{quote(subject, safe='')}/method-skill-center/browse/{scene}",
            json=query,
        )
        return body

    async def method_skill_center_incubation_methods(
        self,
        runtime,
        subject,
        *,
        limit,
        offset,
        all_versions=False,
        declaration=None,
        references=None,
        goal=None,
    ):
        params = urlencode(
            {
                "limit": limit,
                "offset": offset,
                "all_versions": str(all_versions).lower(),
            }
        )
        _, body = await self._client(runtime).request(
            "POST",
            f"{USERS}/{quote(subject, safe='')}/method-skill-center/"
            f"incubation-methods?{params}",
            json={
                "declaration": declaration,
                **({"goal": goal} if goal else {}),
                **({"references": references} if references is not None else {}),
            },
        )
        rows = body.get("items") if isinstance(body, dict) else None
        if not isinstance(rows, list) or len(rows) > limit:
            raise BadGatewayError("Invalid runtime registration page")
        return rows

    async def planning_capabilities(self, runtime: str) -> dict[str, Any]:
        import hashlib
        import json

        _, body = await self._client(runtime).request("GET", "/planning-capabilities")
        if not isinstance(body, dict):
            raise BadGatewayError("Invalid planning capabilities")
        proof = {k: v for k, v in body.items() if k != "digest"}
        fingerprint = (
            "sha256:"
            + hashlib.sha256(
                json.dumps(
                    proof, sort_keys=True, ensure_ascii=False, separators=(",", ":")
                ).encode()
            ).hexdigest()
        )
        required = {
            "sequence",
            "join",
            "independent_review",
            "object_batch",
            "conditional",
        }
        if (
            body.get("contract")
            not in ("knowbench/consumer-planning/v1", "knowbench/consumer-planning/v2")
            or body.get("digest") != fingerprint
            or not isinstance(body.get("patterns"), dict)
            or set(body["patterns"]) != required
            or any(type(v) is not bool for v in body["patterns"].values())
        ):
            raise BadGatewayError("Unverified runtime planning capabilities")
        features = {key: body.get(key, False) for key in ("script", "material_read")}
        if any(type(value) is not bool for value in features.values()):
            raise BadGatewayError("Unverified runtime planning capabilities")
        return {"digest": fingerprint, "patterns": body["patterns"], **features}

    async def formal_method_sources(
        self, runtime: str, subject: str, classification: Filter | None
    ) -> dict[str, Any]:
        status, body = await self._client(runtime).request(
            "POST",
            f"{USERS}/{quote(subject, safe='')}/formal-method-sources",
            json={
                "classification": classification.model_dump(mode="json")
                if classification
                else None
            },
            accept=(400, 409, 422),
        )
        if status == 409:
            raise ConcurrencyConflictError(
                "Refresh classification", code="method_resource_changed"
            )
        if status in (400, 422):
            raise BadRequestError("Invalid service specialty", code="invalid_specialty")
        try:
            if (
                not isinstance(body, dict)
                or set(body) != {"items", "labels", "specialty_matches"}
                or not isinstance(body["items"], list)
                or not isinstance(body["labels"], list)
                or len(body["labels"]) != len(body["items"])
            ):
                raise ValueError("Invalid source catalog")
            items = [FormalMethodSource.model_validate(item) for item in body["items"]]
            if any(item.kind == "registered_instruction" for item in items):
                raise ValueError("Standalone instructions are not selectable resources")
            if any(item.lookup and item.asset_id is not None for item in items):
                raise ValueError("Lookup catalog contains a private installation")
            matches = body["specialty_matches"]
            if classification is None:
                if matches is not None:
                    raise ValueError("Unexpected match list")
            else:
                checked = _MATCHES.validate_python(matches, strict=True)
                for index, match in checked.items():
                    paths = match.paths + match.suggestions
                    if (
                        not index.isascii()
                        or not index.isdecimal()
                        or str(int(index)) != index
                        or int(index) >= len(items)
                        or items[int(index)].kind
                        not in ("registered_script", "skill_instruction", "mcp")
                        or any(not p.strip() for p in paths)
                        or len(set(paths)) != len(paths)
                    ):
                        raise ValueError("Invalid specialty match")
                matches = _MATCHES.dump_python(checked, mode="json")
            labels = []
            programs = _ProgramCatalog()
            for item, raw in zip(items, body["labels"], strict=True):
                if item.kind == "registered_script":
                    label = _ProgramText.model_validate(raw)
                    programs.check(item, label)
                    labels.append(label.model_dump())
                    continue
                if item.kind in ("skill_instruction", "skill_script") or (
                    item.kind == "mcp" and raw is not None
                ):
                    labels.append(_ResourceText.model_validate(raw).model_dump())
                elif raw is None:
                    labels.append(None)
                else:
                    raise ValueError("Unexpected display text for source")
            return {
                "items": [item.model_dump(mode="json") for item in items],
                "labels": labels,
                "specialty_matches": matches,
            }
        except (ValueError, TypeError) as exc:
            raise BadGatewayError(
                "Invalid formal method source catalog", code="formal_sources_invalid"
            ) from exc

    async def program_samples(
        self, runtime: str, subject: str, query: SampleQuery
    ) -> SampleComparison:
        params = urlencode(query.model_dump(mode="json", exclude_none=True))
        status, body = await self._client(runtime).request(
            "GET",
            f"{USERS}/{quote(subject, safe='')}/formal-method-sources"
            f"/program-samples?{params}",
            accept=(404, 409),
        )
        if status in (404, 409):
            raise ConcurrencyConflictError(
                "Review the two program versions", code="method_resource_changed"
            )
        try:
            page = SampleComparison.model_validate(body)
            if page.query != query:
                raise ValueError("Changed trial scope")
            return page
        except (TypeError, ValueError) as exc:
            raise BadGatewayError(
                "Invalid program comparison", code="formal_sources_invalid"
            ) from exc

    async def operation_interface(
        self, runtime: str, subject: str, reference: str
    ) -> OperationInterface:
        status, body = await self._client(runtime).request(
            "GET",
            f"{USERS}/{quote(subject, safe='')}/formal-method-sources"
            f"/operations/{quote(reference, safe=':')}",
            accept=(404, 409),
        )
        if status in (404, 409):
            raise ConcurrencyConflictError(
                "Review the current operation", code="method_resource_changed"
            )
        try:
            operation = OperationInterface.model_validate(body)
            if operation.source.fingerprint() != reference:
                raise ValueError("Unexpected operation")
            return operation
        except (ValueError, TypeError) as exc:
            raise BadGatewayError(
                "Invalid operation interface", code="formal_sources_invalid"
            ) from exc

    async def program_interface(
        self,
        runtime: str,
        subject: str,
        source_id: UUID,
        version: int,
        digest: str,
        entry: str,
    ) -> ProgramInterface:
        status, body = await self._client(runtime).request(
            "GET",
            f"{USERS}/{quote(subject, safe='')}/formal-method-sources"
            f"/programs/{source_id}/{version}?"
            + urlencode({"digest": digest, "entry": entry}),
            accept=(404, 409),
        )
        if status in (404, 409):
            raise ConcurrencyConflictError(
                "Review the current program version", code="method_resource_changed"
            )
        try:
            program = ProgramInterface.model_validate(body)
            if (program.source_id, program.version, program.digest, program.entry) != (
                source_id,
                version,
                digest,
                entry,
            ):
                raise ValueError("Wrong program version")
            return program
        except (ValueError, TypeError) as exc:
            raise BadGatewayError(
                "Invalid program interface", code="formal_sources_invalid"
            ) from exc

    async def submit_formal_method_validation(
        self, runtime: str, request: Any
    ) -> dict[str, Any]:
        return await self._submit_formal(runtime, "/formal-method-validations", request)

    async def _submit_formal(self, runtime, path, request):
        try:
            _, body = await self._client(runtime).request(
                "POST", path, json=request.model_dump(mode="json", by_alias=True)
            )
        except BadGatewayError as exc:
            if exc.code == "runtime_capability_gap":
                raise ConcurrencyConflictError(
                    "The runner cannot execute the requested collaboration",
                    code=exc.code,
                ) from exc
            raise
        return body

    async def program_checks(
        self, runtime, subject, request_id, method_id, workdraft_id, after
    ):
        query = dict(
            owner_subject=subject,
            request_id=str(request_id),
            method_id=str(method_id),
            workdraft_id=str(workdraft_id),
        )
        if after:
            query["after"] = str(after)
        _, body = await self._client(runtime).request(
            "GET", "/formal-method-validations?" + urlencode(query)
        )
        return body

    async def formal_method_validation(
        self, runtime: str, subject: str, run_id: str
    ) -> dict[str, Any]:
        _, body = await self._client(runtime).request(
            "GET",
            f"/formal-method-validations/{quote(run_id, safe='')}?"
            + urlencode({"owner_subject": subject}),
        )
        return body

    async def review_formal_models(self, runtime, request):
        return await self._submit_formal(
            runtime, "/formal-method-executions/model-review", request
        )

    async def submit_formal_method_execution(self, runtime, request):
        return await self._submit_formal(runtime, "/formal-method-executions", request)

    async def formal_method_execution(self, runtime, subject, run_id):
        _, body = await self._client(runtime).request(
            "GET",
            f"/formal-method-executions/{quote(run_id, safe='')}?"
            + urlencode({"owner_subject": subject}),
        )
        return body

    async def receive_trial_branch(self, runtime, subject, run_id, command):
        _, body = await self._client(runtime).request(
            "POST",
            f"/formal-method-executions/{quote(run_id, safe='')}/step-deliveries?"
            + urlencode({"owner_subject": subject}),
            json=command.model_dump(mode="json"),
        )
        return body

    async def prepare_trial_review(self, runtime, subject, run_id, command):
        status, body = await self._client(runtime).request(
            "POST",
            f"/formal-method-executions/{quote(run_id, safe='')}/branch-review?"
            + urlencode({"owner_subject": subject}),
            json=command.model_dump(mode="json"),
            accept=(409,),
        )
        if status == 409:
            raise ConcurrencyConflictError(
                "Reopen the reviewed branch after a version conflict",
                code="review_scope_changed",
            )
        return body

    async def cancel_formal_method_execution(self, runtime, subject, run_id):
        _, body = await self._client(runtime).request(
            "POST",
            f"/formal-method-executions/{quote(run_id, safe='')}/cancel?"
            + urlencode({"owner_subject": subject}),
        )
        return body

    async def decide_formal_method_execution(self, runtime, run_id, call_id, decision):
        _, body = await self._client(runtime).request(
            "POST",
            f"/formal-method-executions/{quote(run_id, safe='')}/actions/"
            f"{quote(call_id, safe='')}",
            json=decision.model_dump(mode="json"),
        )
        return body

    async def register_formal_method(self, runtime: str, frozen: Any) -> dict[str, Any]:
        _, body = await self._client(runtime).request(
            "POST",
            "/formal-method-registrations",
            json=frozen.model_dump(mode="json", by_alias=True),
        )
        return body

    async def select_incubation_binding(self, runtime, document):
        _, body = await self._client(runtime).request(
            "PUT", "/incubation-tool-binding", json=document
        )
        return body

    async def incubation_tool_versions(
        self,
        runtime,
        subject,
        *,
        reference=None,
        after=None,
        declaration=None,
        goal=None,
    ):
        _, body = await self._client(runtime).request(
            "POST",
            "/incubation-tool-versions",
            json={
                "subject": subject,
                "reference": reference.model_dump(mode="json") if reference else None,
                "after": after,
                "declaration": declaration,
                **({"goal": goal} if goal else {}),
            },
        )
        return body

    async def formal_self_review(self, runtime, owner, reference):
        _, body = await self._client(runtime).request(
            "POST",
            "/formal-method-self-review?" + urlencode({"subject": owner}),
            json=reference,
        )
        return body

    async def formal_method_registration(
        self, runtime: str, subject: str, method_id: str, version: int
    ) -> dict[str, Any] | None:
        status, body = await self._client(runtime).request(
            "GET",
            f"/formal-method-registrations/{quote(method_id, safe='')}/"
            f"versions/{version}?" + urlencode({"owner_subject": subject}),
            accept=(404,),
        )
        return None if status == 404 else body

    async def model_key(self, runtime: str, subject: str) -> bool | None:
        """用户填了能用的模型 key 没有（SDD 0046 第三节「没填不能发起」）：运行方的
        `GET /users/{subject}/readiness` 回 `{"model_key": true|false}`。运行方还没有
        这个接口（404）回 None：说不准就不拦，跑起来照旧会停在「没有沙箱」。"""
        status, body = await self._client(runtime).request(
            "GET", f"{USERS}/{quote(subject, safe='')}/readiness", accept=(404,)
        )
        if status == 404:
            return None
        found = body.get("model_key") if isinstance(body, dict) else None
        if not isinstance(found, bool):
            raise BadGatewayError(
                "The runtime answered readiness without model_key",
                code="runtime_readiness_invalid",
            )
        return found

    async def outputs(
        self, runtime: str, run_id: str, case_id: str
    ) -> CaseOutputsV1 | None:
        """一条用例跑完后的成稿与各步交回物（SDD 0037）。

        运行方说这条用例没有（没取、已清空）回 None。运行方还是旧版、没有这个接口
        （404 而不是运行方自己的 not_found）当暂时取不到：升级混跑时一次碰到旧实例
        不该永远记成没有。
        """
        run, case = quote(run_id, safe=""), quote(case_id, safe="")
        status, body = await self._client(runtime).request(
            "GET", f"{TEST_RUNS}/{run}/cases/{case}/outputs", accept=(404,)
        )
        if status == 404:
            if isinstance(body, dict) and body.get("code") == "not_found":
                return None
            raise ServiceUnavailableError(
                "The runtime cannot give outputs yet",
                code="runtime_outputs_unsupported",
            )
        return _outputs(body, run_id, case_id)


def _outputs(body: Any, run_id: str, case_id: str) -> CaseOutputsV1:
    try:
        found = CaseOutputsV1.model_validate(body)
    except ValueError as exc:
        raise BadGatewayError(
            "The runtime answered outside knowbot-test-run/v1",
            code="test_run_contract_invalid",
        ) from exc
    if (found.run_id, found.case_id) != (run_id, case_id):
        raise BadGatewayError("The runtime answered another case", code="run_mismatch")
    return found


def _incubation(body: Any, incubation_id: str) -> IncubationResultV1:
    try:
        found = IncubationResultV1.model_validate(body)
    except ValueError as exc:
        raise BadGatewayError(
            "The runtime answered outside knowbot-incubation/v1",
            code="incubation_contract_invalid",
        ) from exc
    if found.incubation_id != incubation_id:
        raise BadGatewayError(
            "The runtime answered another round", code="incubation_mismatch"
        )
    return found


class KnowbenchIncubationClient:
    """交 knowbench 跑孵化的一轮（服务关系 knowbench:incubate，契约
    knowbot-incubation/v1）：提交（幂等）、查、取消。"""

    def __init__(self, environ: Mapping[str, str] | None = None, **client_options: Any):
        self._environ = environ
        self._options = client_options
        self._client: ServiceClient | None = None

    def configured(self) -> bool:
        return service_relation(INCUBATOR, "incubate", self._environ) is not None

    def _service(self) -> ServiceClient:
        if self._client is None:
            relation = service_relation(INCUBATOR, "incubate", self._environ)
            if relation is None:
                raise ServiceUnavailableError(
                    "Incubation on knowbench is not configured",
                    code="incubation_unconfigured",
                )
            self._client = ServiceClient(relation, **self._options)
        return self._client

    async def start(self, request: IncubationRequestV1) -> IncubationResultV1:
        _, body = await self._service().request(
            "POST", INCUBATIONS, json=request.model_dump(mode="json", by_alias=True)
        )
        return _incubation(body, request.incubation_id)

    async def status(self, incubation_id: str) -> IncubationResultV1:
        _, body = await self._service().request(
            "GET", f"{INCUBATIONS}/{quote(incubation_id, safe='')}"
        )
        return _incubation(body, incubation_id)

    async def cancel(self, incubation_id: str) -> IncubationResultV1:
        _, body = await self._service().request(
            "POST", f"{INCUBATIONS}/{quote(incubation_id, safe='')}/cancel"
        )
        return _incubation(body, incubation_id)


def _market_manifest_digest(manifest: dict[str, Any]) -> str:
    # KnowMart hashes the validated envelope, including defaults for omitted fields.
    document = {"tagline": "", "bindings": [], **manifest}
    document["bindings"] = [
        {
            key: value
            for key, value in binding.items()
            if value is not None
            or key not in ("rendition_kind", "rendition_no", "rendition_sha256")
        }
        for binding in document["bindings"]
    ]
    return "sha256:" + manifest_digest(document)


class KnowmartDeliveryClient:
    """交 knowmart、停用 knowmart 里的某一版（服务关系 knowmart:deliver）。"""

    def __init__(self, environ: Mapping[str, str] | None = None, **client_options: Any):
        self._environ = environ
        self._options = client_options
        self._client: ServiceClient | None = None

    def _service(self) -> ServiceClient:
        if self._client is None:
            relation = service_relation("knowmart", "deliver", self._environ)
            if relation is None:
                raise ServiceUnavailableError(
                    "Delivery to knowmart is not configured",
                    code="knowmart_unconfigured",
                )
            self._client = ServiceClient(relation, **self._options)
        return self._client

    async def formal_self_listing(self, document):
        _, body = await self._service().request(
            "POST", "/formal-methods/self-listings", json=document
        )
        return body

    async def deliver(
        self,
        *,
        delivery_id: str,
        owner_subject: str,
        knowbot_ref: str,
        manifest: dict[str, Any],
        request_public: bool = False,
        category: str | None = None,
    ) -> dict[str, Any]:
        """请求体照契约 `knowbot-delivery/v1`
        （锁 contracts/knowmart-delivery-v1-lock.json）。"""
        body_out: dict[str, Any] = {
            "delivery_id": delivery_id,
            "owner_subject": owner_subject,
            "knowbot_ref": knowbot_ref,
            "manifest": manifest,
        }
        if request_public:
            body_out["request_public"] = True
        if category is not None:
            body_out["category"] = category
        _, body = await self._service().request("POST", "/deliveries", json=body_out)
        if (
            not isinstance(body, dict)
            or not isinstance(body.get("knowbot_id"), str)
            or not body["knowbot_id"].strip()
            or not isinstance(body.get("version"), str)
            or body["version"] != manifest.get("version")
            or body.get("digest") != _market_manifest_digest(manifest)
        ):
            raise BadGatewayError(
                "KnowMart receipt does not match the delivered manifest",
                code="knowmart_contract_invalid",
            )
        found = {key: body[key] for key in ("knowbot_id", "version", "digest")}
        if isinstance(body.get("listing_status"), str):
            found["listing_status"] = body["listing_status"]
        return found

    async def stop(self, *, owner_subject: str, knowbot_id: str, version: str) -> None:
        owner, knowbot = quote(owner_subject, safe=""), quote(knowbot_id, safe="")
        number = quote(version, safe="")
        await self._service().request(
            "POST", f"/owners/{owner}/knowbots/{knowbot}/versions/{number}/stop"
        )

    async def withdraw_public(
        self, *, owner_subject: str, knowbot_id: str, version: str
    ) -> None:
        owner, knowbot = quote(owner_subject, safe=""), quote(knowbot_id, safe="")
        number = quote(version, safe="")
        await self._service().request(
            "POST",
            f"/owners/{owner}/knowbots/{knowbot}/versions/{number}/withdraw-public",
        )

    async def versions(
        self, *, owner_subject: str, knowbot_ref: str
    ) -> list[dict[str, Any]]:
        """knowmart 里这个引用各版现在怎样（在售、待处理与原因、停用）。"""
        owner, ref = quote(owner_subject, safe=""), quote(knowbot_ref, safe="")
        _, body = await self._service().request(
            "GET", f"/owners/{owner}/sources/{ref}/versions"
        )
        found = body.get("versions") if isinstance(body, dict) else None
        if not isinstance(found, list):
            raise BadGatewayError(
                "knowmart answered without versions", code="knowmart_contract_invalid"
            )
        return [v for v in found if isinstance(v, dict)]

    async def set_unlisted(
        self, *, owner_subject: str, knowbot_ref: str, version: str, outcome: str
    ) -> None:
        owner, ref = quote(owner_subject, safe=""), quote(knowbot_ref, safe="")
        number = quote(version, safe="")
        await self._service().request(
            "PUT",
            f"/owners/{owner}/sources/{ref}/unlisted/{number}",
            json={"outcome": outcome},
        )


class _SpecialtyMatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paths: list[str]
    suggestions: list[str]


_MATCHES = TypeAdapter(dict[str, _SpecialtyMatch])


class _ResourceText(BaseModel):
    """Visible only in the live picker. It is never part of a procedure."""

    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=100)
    purpose: str = Field(max_length=280)
    category: str = Field(max_length=80)


class _ProgramText(_ResourceText):
    recommended: bool = Field(strict=True)


class _ProgramCatalog:
    """A recommendation belongs to a version. Each launch choice remains distinct."""

    def __init__(self):
        self.versions: dict[tuple[str, str], tuple[str, _ProgramText]] = {}
        self.entries: set[tuple[str, str, str]] = set()
        self.recommended: dict[str, str] = {}

    def check(self, item: FormalMethodSource, label: _ProgramText) -> None:
        version = (item.source, item.version)
        pin = (item.digest, label)
        if self.versions.setdefault(version, pin) != pin:
            raise ValueError("Conflicting program version")
        entry = (*version, item.entry)
        if entry in self.entries:
            raise ValueError("Duplicate program entry")
        self.entries.add(entry)
        if label.recommended and (
            item.license_basis == "pending"
            or self.recommended.setdefault(*version) != item.version
        ):
            raise ValueError("Invalid program recommendation")
