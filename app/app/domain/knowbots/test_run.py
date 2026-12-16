"""测试契约 `knowbot-test-run/v1`（SDD 0027 决定 12）：knowlab 定，运行方实现。

knowlab 后端把一份草稿清单、验收用例（带测试集）、预算与超时交给运行方；运行方在
作者（数据的所有者）的账号下、他接入的电脑上、用他的模型 key 跑（`runner`，decisions ⑯：
平台测试也一样，平台的测试账号与测试电脑不再用于测试）。测试一次要几分钟到几十分钟，所以是异步的：

- `POST /api/internal/v1/knowbot-runtime/test-runs`：提交，回 202 与当前状态。
  同一个 run_id 重复提交是幂等的：内容相同回原状态，不同则 409。
- `GET /api/internal/v1/knowbot-runtime/test-runs/{run_id}`：查状态与结果，
  knowlab 轮询。
- `POST /api/internal/v1/knowbot-runtime/test-runs/{run_id}/answers`：回答待回答的
  问题。有人值守（所有者 2026-10-16）：跑到要人决定的地方，状态是 waiting，结果里
  列出问题；knowlab 这边运营答跑法、用户答投资判断，答完运行方接着跑。同一个问题
  重复回答：内容相同回原状态，不同则 409。等人的时间不计入超时，最长 max_wait_seconds。
- `GET/POST …/test-runs/{run_id}/permissions/{interaction_id}`
  由 KnowLab 作者试跑页查询执行许可、提交原生选项或查回决定。经办端只看等待进度。
- `POST /api/internal/v1/knowbot-runtime/test-runs/{run_id}/cancel`：停下这次测试，回
  当前状态（停了是 cancelled）。knowlab 在作者撤回交付、审核员审成不过时停平台重跑，
  免得接着在作者电脑上花作者的钱（SDD 0046 第五节，10-30 交付审查第 4 条）。运行方还
  没有这个接口时回 404，knowlab 照样撤掉这次签的授权、把测试记成平台出错。
- `GET /api/internal/v1/knowbot-runtime/test-runs/{run_id}/cases/{case_id}/outputs`：
  一条用例跑完后的产出：成稿与各步交回物（SDD 0037，v1 冻结后加的接口）。运行方
  在那条用例记结果时取好；还没有、或这次测试没取的，404。

结果（上面第二个接口）只有每条用例通过与否、每步哪条验收没过、用户给的期望是否
满足、花了多少，不含分析内容，每次刷新整份拉也小。分析内容只走产出接口：运营看
来验证这一稿，用户看自己的、作验收依据（所有者 2026-10-19「草稿毕竟要测试人员
写啊，看不到成稿如何验证草稿」，`C-L3`；取代 0027「不回任何分析内容」）。契约文
件由 schema.py 生成，放父仓 contracts/knowbot-test-run/v1/。
"""

from __future__ import annotations

import json
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

CONTRACT = "knowbot-test-run/v1"
RUN_ID = r"^[A-Za-z0-9._:-]{8,128}$"
CASE_ID = r"^[A-Za-z0-9._-]{1,64}$"


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RowSelection(Strict):
    """在 path 指向的表中按列值唯一选行，再从该行的 field 点号路径取值。"""

    where: dict[str, str | int | float | bool] = Field(min_length=1, max_length=8)
    field: str = Field(min_length=1, max_length=256)

    @model_validator(mode="after")
    def _valid_columns(self) -> RowSelection:
        import math

        if any(not k.strip() or len(k) > 128 for k in self.where):
            raise ValueError("row columns must be nonblank and at most 128 characters")
        if any(
            isinstance(v, float) and not math.isfinite(v) for v in self.where.values()
        ):
            raise ValueError("row values must be finite")
        if not self.field.strip():
            raise ValueError("row field must not be blank")
        return self


class Expectation(Strict):
    """用户定的「怎样算对」：在最后的交回物里，某一项应当等于、约等于或包含什么。"""

    artifact: str = Field(min_length=1, max_length=128)  # 哪个交回物
    path: str = Field(min_length=1, max_length=256)  # 交回物里的哪一项，点号路径
    kind: Literal["equals", "approx", "contains"]
    value: str | int | float | bool
    # approx 的相对误差，例如 0.01 是 1%；别的 kind 不用
    tolerance: float | None = Field(default=None, ge=0, le=1)
    row: RowSelection | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _tolerance_only_for_approx(self) -> Expectation:
        if (self.kind == "approx") != (self.tolerance is not None):
            raise ValueError("tolerance is required for approx and only for approx")
        if self.kind == "approx" and isinstance(self.value, (str, bool)):
            raise ValueError("approx needs a number")
        return self


class CaseInput(Strict):
    question: str = Field(min_length=1, max_length=4000)
    # 开步前的提问（分身清单里各步的 ask_before）预先给好的答案：提问 id → 答案
    answers: dict[str, str] = Field(default_factory=dict, max_length=64)


class Runner(Strict):
    """谁跑这次测试（SDD 0046 第三节，decisions ⑯）：只有用户本人——跑在他接入的电脑、
    他选的工作区根目录、他的模型 key，他出钱。平台测试也在作者的账号下跑，平台的测试
    账号与测试电脑不再用于测试（10-28 起必填，原为可选、缺省是平台的测试账号）。"""

    kind: Literal["user"]
    environment_id: str = Field(pattern=r"^[0-9a-f-]{36}$")
    workspace_root: str = Field(min_length=1, max_length=1024)


class PinnedInput(Strict):
    """测试集里钉住的一份（清单 v2，SDD 0043 第 2.9 节）：资料、内容版本、读法与摘要、
    权利依据。"""

    material_id: str = Field(min_length=1, max_length=64)
    version_no: int = Field(ge=1)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    rendition_kind: str | None = Field(
        default=None, max_length=16, exclude_if=lambda value: value is None
    )
    rendition_no: int | None = Field(
        default=None, ge=1, exclude_if=lambda value: value is None
    )
    rendition_sha256: str | None = Field(
        default=None,
        pattern=r"^[0-9a-f]{64}$",
        exclude_if=lambda value: value is None,
    )
    basis: Literal["display", "reference", "public", "frozen_binding"]
    basis_ref: str = Field(min_length=1, max_length=160)
    name: str = Field(min_length=1, max_length=255)
    media_type: str = Field(default="", max_length=128)
    size_bytes: int = Field(default=0, ge=0)


class CaseData(Strict):
    """一条用例用的数据（清单 v2，SDD 0046 第三节）：knowbase 签的这条用例的测试运行
    授权与钉住的几份。用例带了就不跑第 0 步；回答 `data` 问题时也是这个形状（几份都
    不要时 items 为空、不带授权）。"""

    grant_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        exclude_if=lambda value: value is None,
    )
    items: tuple[PinnedInput, ...] = Field(default=(), max_length=200)

    @model_validator(mode="after")
    def _grant_with_items(self) -> CaseData:
        if bool(self.items) != (self.grant_id is not None):
            raise ValueError("pinned items come with their grant, and only then")
        return self


class RunCase(Strict):
    case_id: str = Field(pattern=CASE_ID)
    input: CaseInput
    expectations: tuple[Expectation, ...] = Field(default=(), max_length=64)
    # 清单 v2：这条用例的测试集（带了就不跑第 0 步）；没有时不进摘要
    data: CaseData | None = Field(default=None, exclude_if=lambda value: value is None)


class Budget(Strict):
    limit: str = Field(pattern=r"^[0-9]{1,6}(\.[0-9]{1,2})?$")  # 十进制字符串，避免浮点
    currency: Literal["CNY"] = "CNY"


class RunRequestV1(Strict):
    contract: Literal["knowbot-test-run/v1"]
    run_id: str = Field(pattern=RUN_ID)
    # 数据的所有者（Casdoor 用户 id）：用例的测试集与第 0 步取的都是他的数据
    owner_subject: str = Field(pattern=r"^[A-Za-z0-9._:@-]{1,512}$")
    manifest: dict[str, Any]  # knowbot-manifest/v2 草稿；运行方核 runtime 是自己
    cases: tuple[RunCase, ...] = Field(min_length=1, max_length=50)
    budget: Budget
    timeout_seconds: int = Field(ge=60, le=86400)  # 不含等人回答的时间
    # 一个问题最多等多久；过了没人答，那条用例记 needs_human（所有者定 3 天）
    max_wait_seconds: int = Field(default=259200, ge=60, le=604800)
    # 谁跑：用户本人，在他的电脑上（SDD 0046 第三节，decisions ⑯）
    runner: Runner

    @model_validator(mode="after")
    def _unique_cases(self) -> RunRequestV1:
        ids = [c.case_id for c in self.cases]
        if len(ids) != len(set(ids)):
            raise ValueError("case ids must be unique")
        if self.manifest.get("schema") == "knowbot-manifest/v3":
            pack = self.manifest.get("pack")
            planning = pack.get("planning") if isinstance(pack, dict) else None
            finals = planning.get("final_units") if isinstance(planning, dict) else None
            if (
                not isinstance(finals, (list, tuple))
                or not finals
                or any(not isinstance(v, str) for v in finals)
            ):
                raise ValueError(
                    "dynamic test manifests require declared final methods"
                )
            if any(
                e.artifact not in self.expectation_targets(pack, finals)
                for c in self.cases
                for e in c.expectations
            ):
                raise ValueError(
                    "dynamic expectations must name a declared final method"
                )
        return self

    def expectation_targets(
        self, pack: Any, finals: list[str] | tuple[str, ...]
    ) -> set[str]:
        return set(finals)


class RunRequestV2(RunRequestV1):
    """Explicit opt-in to current, single-instance intermediate method assertions.

    Response, answers and archived outputs keep their existing v1 shapes.
    No assertion is allowed to force a method into the user task plan.
    """

    contract: Literal["knowbot-test-run/v2"]

    @model_validator(mode="after")
    def _capability_catalog(self) -> RunRequestV2:
        pack = self.manifest.get("pack")
        if (
            self.manifest.get("schema") != "knowbot-manifest/v3"
            or not isinstance(pack, dict)
            or pack.get("runtime_contract") != "knowbench/dynamic-methods/v3"
        ):
            raise ValueError("v2 test requests require a v3 capability catalog")
        return self

    def expectation_targets(
        self, pack: Any, finals: list[str] | tuple[str, ...]
    ) -> set[str]:
        return method_expectation_targets(pack, finals)


def method_expectation_targets(
    pack: Any, finals: list[str] | tuple[str, ...]
) -> set[str]:
    targets = set(finals)
    for unit in pack.get("method_units", []):
        if not isinstance(unit, dict):
            raise ValueError("invalid method unit")
        contract, selection = unit.get("contract", {}), unit.get("selection", {})
        if not isinstance(contract, dict) or not isinstance(selection, dict):
            raise ValueError("invalid method contract or selection")
        if selection.get("max_calls") == 1 and isinstance(contract.get("step_id"), str):
            targets.add(contract["step_id"])
    return targets


AnyRunRequest = RunRequestV1 | RunRequestV2


class StepResult(Strict):
    step_id: str = Field(min_length=1, max_length=128)
    accepted: bool
    failed_checks: tuple[str, ...] = Field(default=(), max_length=64)  # 没过的验收名
    # 没过的为什么没过，一条一句（哪一格、说了多少、实际多少）；v1 冻结后加的可选字段
    # （审读第 3 条）。数是用户自己数据里的，不是分析内容（C-L5）
    details: tuple[Annotated[str, Field(max_length=200)], ...] = Field(
        default=(), max_length=64
    )


class CaseResult(Strict):
    case_id: str = Field(pattern=CASE_ID)
    # needs_human：跑到需要人决定的地方（没有预设答案的提问、必须人审批、返工用完）
    status: Literal["passed", "failed", "needs_human", "error"]
    steps: tuple[StepResult, ...] = Field(default=(), max_length=200)
    expectations: tuple[bool, ...] = Field(default=(), max_length=64)  # 按请求里的顺序
    note: str | None = Field(default=None, max_length=1000)  # 出错处，不含分析内容


class Cost(Strict):
    spent: str = Field(pattern=r"^[0-9]{1,9}(\.[0-9]{1,6})?$")
    currency: Literal["CNY"] = "CNY"


class Option(Strict):
    id: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=200)


class PendingQuestion(Strict):
    """跑到要人决定的地方。tool_approval：只显示等待作者的进度，决定回原生请求；question：Codex
    反问；ask_before：开步前的提问（key 是清单里提问的 id，答案可记回用例）；data：
    第 0 步或运行中专家提出要哪些数据（`requests`，契约 knowbase `data-request/v1` 的
    形状），作者本人确认，回答带 `data`（SDD 0046 第三节）。"""

    question_id: str = Field(pattern=r"^[A-Za-z0-9._:-]{1,128}$")
    case_id: str = Field(pattern=CASE_ID)
    step_id: str | None = Field(default=None, max_length=128)
    kind: Literal["tool_approval", "question", "ask_before", "data"]
    key: str | None = Field(default=None, max_length=64)
    text: str = Field(min_length=1, max_length=4000)
    options: tuple[Option, ...] = Field(default=(), max_length=20)
    allow_free_text: bool = True
    asked_at: str = Field(min_length=1, max_length=40)
    requests: tuple[dict[str, Any], ...] = Field(
        default=(), max_length=20, exclude_if=lambda value: not value
    )


def first_route(kind: str) -> str | None:
    """原生许可不参与转交，业务澄清先归作者。"""
    return None if kind == "tool_approval" else "user"


class Progress(Strict):
    """跑着的那条用例走到哪了（待办账 135）。

    只有编号、计数、步名和钱，不含交回物内容（C-L5）。
    v1 冻结后加的可选字段：运行方不给也收。
    """

    case_id: str = Field(pattern=CASE_ID)
    cases_done: int = Field(ge=0, le=50)  # 已经跑完几条
    cases_total: int = Field(ge=1, le=50)
    step: int = Field(ge=0, le=200)  # 第几步（从 1 起；0 = 还没开第一步）
    steps_total: int = Field(ge=0, le=200)
    step_title: str = Field(default="", max_length=200)
    attempt: int = Field(default=0, ge=0, le=100)  # 这一步第几次做（重做会加）
    spent: str = Field(
        pattern=r"^[0-9]{1,9}(\.[0-9]{1,6})?$"
    )  # 到现在花了多少，含跑着的这条
    # 这条用例的委托还没开工、排在作者账号下哪件委托后面（只有编号；0034 §三.3）
    queued_behind: str | None = Field(default=None, pattern=r"^[0-9a-f-]{36}$")


RunStatus = Literal[
    "accepted",
    "running",
    "waiting",
    "passed",
    "failed",
    "error",
    "timeout",
    "cancelled",
]
FINAL_STATUSES = frozenset({"passed", "failed", "error", "timeout", "cancelled"})


class RunResultV1(Strict):
    contract: Literal["knowbot-test-run/v1"]
    run_id: str = Field(pattern=RUN_ID)
    status: RunStatus
    cases: tuple[CaseResult, ...] = Field(default=(), max_length=50)
    cost: Cost | None = None
    started_at: str | None = None
    finished_at: str | None = None
    questions: tuple[PendingQuestion, ...] = Field(default=(), max_length=50)
    waited_seconds: int = Field(default=0, ge=0)  # 到现在一共等了人多久
    progress: Progress | None = None  # 没结论时：跑着的那条走到哪了
    error: str | None = Field(default=None, max_length=1000)
    # 还没开跑时在等什么（账 141）：作者的电脑不在线，或还没给出干净的目录。
    # 只在已受理时出现
    blocked: Literal["computer_offline", "folder_not_ready"] | None = None

    @model_validator(mode="after")
    def _waiting_means_questions(self) -> RunResultV1:
        if (self.status == "waiting") != bool(self.questions):
            raise ValueError("waiting has questions and only waiting has questions")
        return self

    @model_validator(mode="after")
    def _blocked_only_before_the_start(self) -> RunResultV1:
        if self.blocked is not None and self.status != "accepted":
            raise ValueError("blocked is only for an accepted run that has not started")
        return self

    @model_validator(mode="after")
    def _passed_means_every_case_passed(self) -> RunResultV1:
        if self.status == "passed" and (
            not self.cases or any(c.status != "passed" for c in self.cases)
        ):
            raise ValueError("a passed run needs every case passed")
        return self

    @property
    def final(self) -> bool:
        return self.status in FINAL_STATUSES


# ---------- 一条用例的产出（SDD 0037）----------
DELIVERABLE_CHARS = 200_000  # 成稿最多这么多字，超了截断
ARTIFACT_BYTES = 200_000  # 一步交回物序列化后最多这么多字节，超了不带、注明多大
RAW_CHARS = 20_000  # 没过的那次交回原文最多这么多字（同工作台排查用的上限）
OUTPUTS_BYTES = 2 * 1024 * 1024  # 一条用例的产出合计


class Deliverable(Strict):
    """这条用例写稿那一步这次真写了的文件（项目内相对路径）与它的文字。"""

    path: str = Field(min_length=1, max_length=1024)
    text: str = Field(max_length=DELIVERABLE_CHARS)
    truncated: bool = False
    step_id: str | None = Field(default=None, max_length=128)  # 哪一步写的


class OutputCheck(Strict):
    label: str = Field(max_length=200)
    passed: bool | None = None  # None：这一次没判到这条
    message: str = Field(default="", max_length=1000)


class StepOutput(Strict):
    """一步的最后一次尝试。

    accepted 带交回物；rejected 带最后一次交回的内容与原文；没开始的 not_reached。
    outcome 的其余几种（failed、over_budget、cancelled、running）同工作台的
    尝试结局。
    """

    step_id: str = Field(min_length=1, max_length=128)
    title: str = Field(default="", max_length=200)
    outcome: Literal[
        "accepted",
        "rejected",
        "failed",
        "over_budget",
        "cancelled",
        "running",
        "not_reached",
    ]
    artifact: Any = None  # 交回物（JSON）；没过的是最后一次交回解析出来的那份
    artifact_omitted_bytes: int | None = Field(default=None, ge=0)  # 太大没带：原来多大
    returned_raw: str | None = Field(default=None, max_length=RAW_CHARS)
    checks: tuple[OutputCheck, ...] = Field(default=(), max_length=64)
    current: bool | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def _artifact_fits(self) -> StepOutput:
        if self.artifact is not None and _bytes(self.artifact) > ARTIFACT_BYTES:
            raise ValueError("an artifact larger than the limit must be omitted")
        return self


class AcceptedOutputRef(Strict):
    id: str = Field(pattern=r"^[0-9a-f-]{36}$")
    version: int = Field(ge=1)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class FinalOutput(Strict):
    """作者的最终方法名 → 此次计划选中的实例与确切已验成果。"""

    method_id: str = Field(min_length=1, max_length=48)
    instance_id: str = Field(min_length=1, max_length=48)
    result: AcceptedOutputRef | None = None
    artifact: Any = None
    artifact_omitted_bytes: int | None = Field(default=None, ge=0)
    deliverable: Deliverable | None = None
    note: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _accepted_content_only(self) -> FinalOutput:
        if self.result is None and any(
            v is not None
            for v in (self.artifact, self.artifact_omitted_bytes, self.deliverable)
        ):
            raise ValueError("final content requires an accepted result reference")
        if self.artifact is not None and _bytes(self.artifact) > ARTIFACT_BYTES:
            raise ValueError("an artifact larger than the limit must be omitted")
        if self.deliverable and self.deliverable.step_id not in (
            None,
            self.instance_id,
        ):
            raise ValueError("final file belongs to another instance")
        return self


class CaseOutputsV1(Strict):
    contract: Literal["knowbot-test-run/v1"]
    run_id: str = Field(pattern=RUN_ID)
    case_id: str = Field(pattern=CASE_ID)
    deliverable: Deliverable | None = None
    deliverable_note: str | None = Field(default=None, max_length=500)  # 为什么没有成稿
    steps: tuple[StepOutput, ...] = Field(default=(), max_length=200)
    error: str | None = Field(
        default=None, max_length=500
    )  # 取产出时出的错，不影响结论
    plan_version: int | None = Field(
        default=None, ge=1, exclude_if=lambda value: value is None
    )
    final_outputs: tuple[FinalOutput, ...] = Field(
        default=(), max_length=30, exclude_if=lambda value: not value
    )

    @model_validator(mode="after")
    def _fits(self) -> CaseOutputsV1:
        if bool(self.final_outputs) != (self.plan_version is not None):
            raise ValueError("dynamic final outputs require their plan version")
        if len({f.method_id for f in self.final_outputs}) != len(
            self.final_outputs
        ) or len({f.instance_id for f in self.final_outputs}) != len(
            self.final_outputs
        ):
            raise ValueError("final method and instance identifiers must be unique")
        if _bytes(self.model_dump(mode="json")) > OUTPUTS_BYTES:
            raise ValueError("the outputs of one case are larger than the limit")
        return self


def _bytes(value: Any) -> int:
    return len(
        json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )


class PermissionChoice(Strict):
    approval_kind: Literal["codex"]
    case_id: str = Field(pattern=CASE_ID)
    subject_digest: str = Field(pattern="^[0-9a-f]{64}$")
    target_state_version: int = Field(strict=True, ge=0)
    decision: Literal["accept", "decline", "cancel"]


class AuthorPermissionDecision(PermissionChoice):
    run_id: str = Field(pattern=RUN_ID)
    interaction_id: UUID


class TrialPermissionDecision(PermissionChoice):
    owner_subject: str = Field(pattern=r"^[A-Za-z0-9._:@-]{1,512}$")


class TrialPermission(Strict):
    run_id: str = Field(pattern=RUN_ID)
    interaction_id: UUID
    case_id: str = Field(pattern=CASE_ID)
    approval_kind: Literal["codex"]
    subject_digest: str = Field(pattern="^[0-9a-f]{64}$")
    target_state_version: int = Field(strict=True, ge=0)
    expires_at: AwareDatetime
    subject: dict[str, Any]
    choices: tuple[Literal["accept", "decline", "cancel"], ...] = Field(max_length=3)
    decision: Literal["accept", "decline", "cancel"] | None

    @model_validator(mode="after")
    def exclusive(self):
        if self.decision is None:
            if (
                not self.choices
                or len(set(self.choices)) != len(self.choices)
                or self.subject.get("approval_kind") != "codex"
                or self.subject.get("capability_call_id") is not None
            ):
                raise ValueError("Expected active native choices")
        elif self.choices or self.subject:
            raise ValueError("Receipts never carry a new approval")
        return self


class Answer(Strict):
    """普通答复只处理选项、补充文字或作者确认的数据。"""

    question_id: str = Field(pattern=r"^[A-Za-z0-9._:-]{1,128}$")
    option_id: str | None = Field(default=None, max_length=64)
    text: str | None = Field(default=None, min_length=1, max_length=4000)
    # 回答 data 问题：作者确认的这条用例的数据（几份都不要时 items 为空）
    data: CaseData | None = Field(default=None, exclude_if=lambda value: value is None)
    answered_by: Literal["operator", "user"]

    @model_validator(mode="after")
    def _one_kind_of_answer(self) -> Answer:
        if self.data is not None:
            if any(v is not None for v in (self.option_id, self.text)):
                raise ValueError("a data answer carries only the data")
            if self.answered_by != "user":
                raise ValueError("only the user confirms the data")
            return self
        if not self.option_id and not self.text:
            raise ValueError("give an option or text")
        return self


class AnswersV1(Strict):
    contract: Literal["knowbot-test-run/v1"]
    answers: tuple[Answer, ...] = Field(min_length=1, max_length=50)
