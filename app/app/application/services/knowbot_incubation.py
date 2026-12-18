"""AI 孵化的一轮（专家孵化方案第八、九节，第十五节第 4 步；decisions ⑮⑯）。

只有作者本人（web端）：不是自己的名称、不是这个名称的一轮，与没有的一样，都是 404。运营
看不到自助的孵化记录与缺口（SDD 0046 第四节）：管理端没有这些接口，缺口不进运营的问题
列表，按编号来答也是 404。

- 发起：作者点「AI 起草」或「让 AI 改…」一次是一轮（这个名称里第几轮），每轮都由作者点了
  才发，不自动接着跑（钱是他的）。费用上限作者设（默认 20 元）；电脑与目录不给就用上次的
  （上次自助测试或上次孵化，晚的那次），没有回 409 author_has_no_computer。同一份工作稿
  同时只许一轮没结束（409 incubation_running）。交出去的：创意最新一版拼成的种子、当前
  工作稿与每格出处、作者答过的孵化缺口（问题、提议、答复）、作者挑的数据的格式（挑的时候
  记在工作稿上，knowbot_library）、作者勾了才带的最近一次测试报告（第 8.4 节）、费用上限
  与超时、在哪跑。作者在 knowbench 还没填模型 key 的发起前就拦（409 model_key_missing，
  SDD 0046 第三节）。
- 取回：页面轮询时刷新一次（同自助测试），后台每分钟也刷一次没结束的（作者不开页面也
  更新，tasks/knowbot_refresh）：问运行方，记状态、花费、委托号；成了存交回，核出处
  （incubation_rounds.review），缺口写进问题表（kind gap，归作者本人，进待办）。
- 取消：没结束的交运行方取消，记它回的状态。
- 接受建议（第 8.3 节）：接受 / 改了再接受 / 不要。接受照 op 改工作稿，改动到的每一格记
  一条接受记录（suggestion_ref = 孵化号:建议号），出处按引到的那一行：创意原句记
  `user_text`（idea 引用），答过的缺口记 `user_confirmed`（question 引用），提议记
  `user_confirmed`（引接受记录）；改了再接受的每格记一条编辑记录，出处 `user_text`。出处
  核不上的只能改了再接受。带 revision，对不上 409（同工作稿）。一步的全部建议可以
  一键接受（accept_step），核不上的、放不上去的跳过。
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from pydantic import ValidationError

from app.application.errors.exceptions import (
    AppException,
    BadRequestError,
    ConcurrencyConflictError,
    NotFoundError,
    ServiceUnavailableError,
)
from app.application.ports.knowbots import (
    IncubationClient,
    IncubationRecord,
    KnowlabRepository,
    QuestionRecord,
    RequestRecord,
    RuntimeTestClient,
    TestRecord,
    WorkdraftRecord,
)
from app.application.services.knowbot_grants import live_incubation
from app.application.services.knowbot_service import parse_id, require_model_key
from app.application.services.knowbot_workdraft import (
    AUTHOR,
    KnowbotWorkdraftService,
    parse_body,
)
from app.domain.knowbots.incubation import (
    CONTRACT,
    Handback,
    IncubationRequestV1,
    IncubationResultV1,
    Suggestion,
)
from app.domain.knowbots.incubation_rounds import (
    ACTIVE_ROUNDS,
    apply_suggestion,
    related,
    review,
    seed_of,
    source_of,
)
from app.domain.knowbots.lifecycle import draft_label
from app.domain.knowbots.selection import NodeEdit
from app.domain.knowbots.workdraft import (
    WorkdraftBody,
    cells,
    empty_body,
    idea_ref,
)

log = logging.getLogger(__name__)


REFRESH_BATCH = 200  # 后台一次最多刷新几轮（多的下一次再刷）
DEFAULT_TIMEOUT_SECONDS = 3600  # 同自助测试的默认
PROPOSAL = "proposal"  # 缺口答「按提议」的选项编号
AS_PROPOSED = "按提议"


def _conflict(message: str, code: str) -> ConcurrencyConflictError:
    return ConcurrencyConflictError(message, code=code)


def answer_text(question: QuestionRecord) -> str:
    """作者对一个缺口的答复，交给运行方的那句话：按提议、选的那一项、自己写的。"""
    answer = question.answer or {}
    said: list[str] = []
    option = answer.get("option_id")
    if option == PROPOSAL:
        said.append(AS_PROPOSED)
    elif option:
        said.append(
            next(
                (
                    str(o.get("label"))
                    for o in question.options
                    if o.get("id") == option
                ),
                str(option),
            )
        )
    if answer.get("text"):
        said.append(str(answer["text"]))
    return "；".join(said)


def _suggestion(record: IncubationRecord, suggestion_id: str) -> Suggestion:
    handback = Handback.model_validate(record.handback or {})
    found = next((s for s in handback.suggestions if s.id == suggestion_id), None)
    if found is None:
        raise NotFoundError("No such suggestion", code="suggestion_not_found")
    return found


class KnowbotIncubationService:
    def __init__(
        self,
        repo: KnowlabRepository,
        incubator: IncubationClient,
        runtimes: RuntimeTestClient,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.repo = repo
        self.incubator = incubator
        self.runtimes = runtimes
        self.now = now
        self.workdrafts = KnowbotWorkdraftService(repo, now=now)

    async def _request(self, owner_subject: str, request_id: str) -> RequestRecord:
        request = await self.repo.get_request(parse_id(request_id, "request"))
        if request is None or request.owner_subject != owner_subject:
            raise NotFoundError("No such request", code="request_not_found")
        return request

    async def mine(
        self, owner_subject: str, request_id: str, incubation_id: str
    ) -> tuple[RequestRecord, IncubationRecord]:
        """自己的名称里的一轮；别人的、别的名称的与没有的一样，都是 404。"""
        request = await self._request(owner_subject, request_id)
        found = await self.repo.get_incubation(parse_id(incubation_id, "incubation"))
        if found is None or found.request_id != request.id:
            raise NotFoundError("No such incubation", code="incubation_not_found")
        return request, found

    async def rounds(
        self, owner_subject: str, request_id: str
    ) -> Sequence[IncubationRecord]:
        """这个名称的各轮，第一轮在前。"""
        request = await self._request(owner_subject, request_id)
        return await self.repo.list_incubations(request_id=request.id)

    async def gaps(self, record: IncubationRecord) -> Sequence[QuestionRecord]:
        return await self.repo.list_gaps(incubation_id=record.id)

    # ---------- 电脑 ----------
    async def _last(self, owner_subject: str) -> dict[str, str] | None:
        """上次用的电脑与目录：上次自助测试与上次孵化里晚的那次。"""
        found: list[tuple[datetime, str, str]] = []
        test = await self.repo.last_self_test(owner_subject)
        if test is not None and test.environment_id and test.workspace_root:
            found.append((test.started_at, test.environment_id, test.workspace_root))
        for record in await self.repo.list_incubations(owner_subject=owner_subject):
            at = record.started_at or record.created_at
            if at is not None:
                found.append((at, record.environment_id, record.workspace_root))
        if not found:
            return None
        _, environment_id, workspace_root = max(found, key=lambda f: f[0])
        return {"environment_id": environment_id, "workspace_root": workspace_root}

    async def computers(self, owner_subject: str, request_id: str) -> dict[str, Any]:
        """选电脑（第 8.5 节，同自助测试）：他接入过的电脑与上次用的那台与目录。"""
        request = await self._request(owner_subject, request_id)
        return {
            "computers": await self.runtimes.computers(request.runtime, owner_subject),
            "last": await self._last(owner_subject),
            # 模型 key 填了没有：没填页面先拦（SDD 0046 第三节），None 是说不准
            "model_key": await self.runtimes.model_key(request.runtime, owner_subject),
        }

    async def capabilities(self, owner_subject: str, request_id: str) -> dict[str, Any]:
        from app.domain.knowbots.managed_authoring import CODE, MESSAGE

        await self._request(owner_subject, request_id)
        raise BadRequestError(MESSAGE, code=CODE)

    async def _runner(
        self,
        request: RequestRecord,
        environment_id: str | None,
        workspace_root: str | None,
    ) -> dict[str, str]:
        if environment_id and workspace_root:
            return {"environment_id": environment_id, "workspace_root": workspace_root}
        if environment_id or workspace_root:
            raise BadRequestError(
                "Give both the computer and the folder, or neither",
                code="runner_invalid",
            )
        last = await self._last(request.owner_subject)
        if last is not None:
            computers = await self.runtimes.computers(
                request.runtime, request.owner_subject
            )
            there = next(
                (
                    c
                    for c in computers
                    if c.get("environment_id") == last["environment_id"]
                ),
                None,
            )
            if there is not None and last["workspace_root"] in list(
                there.get("roots") or []
            ):
                return last
        raise _conflict(
            "The author has no usable computer yet: pick one, or connect one in "
            "knowbench first",
            "author_has_no_computer",
        )

    # ---------- 发起 ----------
    async def _answers(
        self, request: RequestRecord, platform_grant_id: uuid.UUID | None = None
    ) -> list[QuestionRecord]:
        """这个名称里作者答过的孵化缺口（第二轮起带上）。"""
        gaps = [
            q
            for q in await self.repo.list_gaps(request_ids=[request.id])
            if q.answered_by == "user" and q.answer is not None
        ]
        if platform_grant_id is not None:
            platform_round_ids = {
                r.id
                for r in await self.repo.list_incubations(request_id=request.id)
                if r.platform_grant_id == platform_grant_id
            }
            return [q for q in gaps if q.incubation_id in platform_round_ids]
        return gaps

    async def start(
        self,
        owner_subject: str,
        request_id: str,
        *,
        action: str,
        instruction: str | None = None,
        step_id: str | None = None,
        budget_limit: str | None,
        environment_id: str | None = None,
        workspace_root: str | None = None,
        timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
        platform_grant_id: uuid.UUID | None = None,
        with_test: bool = False,
        selection_revision: int | None = None,
        node_edit: NodeEdit | None = None,
    ) -> IncubationRecord:
        """发起一轮：先记下（排队），再交运行方；交不出去的记失败，照样报错。

        with_test：带上最近一次有结论的测试的报告（只许「让 AI 改…」，第 8.4 节）；
        这个名称还没有测出结论的回 409 test_report_missing。"""
        mode = "platform" if platform_grant_id else "self"
        request = await self._request(owner_subject, request_id)
        if node_edit and (action != "revise" or selection_revision is None):
            raise BadRequestError(
                "A goal edit requires an existing planning round",
                code="instruction_invalid",
            )
        if action not in ("draft", "revise"):
            raise BadRequestError("Draft or revise", code="incubation_invalid")
        if (action == "revise") != bool(instruction and instruction.strip()):
            raise BadRequestError(
                "Revise says in one line what to change; draft says nothing",
                code="instruction_invalid",
            )
        if step_id is not None and action != "revise":
            raise BadRequestError(
                "Only revise names a step", code="instruction_invalid"
            )
        if with_test and action != "revise":
            raise BadRequestError(
                "Only revise carries a test report", code="instruction_invalid"
            )
        if platform_grant_id is not None:
            if budget_limit is not None:
                raise BadRequestError(
                    "Only the author grant sets this cap", code="budget_invalid"
                )
        elif (
            not budget_limit
            or not re.fullmatch(r"[0-9]{1,6}(\.[0-9]{1,2})?", budget_limit)
            or Decimal(budget_limit) <= 0
        ):
            raise BadRequestError("Confirm a positive CNY cap", code="budget_invalid")
        if not self.incubator.configured():
            raise ServiceUnavailableError(
                "Incubation on knowbench is not configured",
                code="incubation_unconfigured",
            )
        await require_model_key(self.runtimes, request)
        runner = await self._runner(request, environment_id, workspace_root)
        report = await self._latest_test(request) if with_test else None
        selection_context = None
        if selection_revision is not None:
            from app.application.services.incubation_selection import SelectionService

            if mode != "self" or with_test or step_id is not None:
                raise BadRequestError(
                    "Invalid selection round", code="incubation_invalid"
                )
            idea = request.idea
            answers = idea.get("answers") or {}
            goal = " ".join(
                filter(
                    None,
                    (
                        request.title,
                        idea.get("question"),
                        answers.get("solves"),
                        answers.get("outputs"),
                        idea.get("skill"),
                    ),
                )
            )[:2000]
            selection_context = await SelectionService(
                self.repo, self.runtimes
            ).catalog(
                owner_subject,
                request_id,
                preferred=node_edit.method if node_edit else None,
                goal=goal,
            )
        async with self.repo.transaction():
            await self.repo.lock_request(request.id)
            if platform_grant_id is not None:
                grant = live_incubation(
                    await self.repo.list_grants([request.id]), self.now()
                )
                if (
                    not grant
                    or grant.status != "active"
                    or grant.id != platform_grant_id
                ):
                    raise NotFoundError("No such request", code="request_not_found")
                budget_limit = f"{grant.budget_limit:.2f}"
            assert budget_limit is not None
            current = await self.repo.get_workdraft(request.id, for_update=True)
            if current is None:  # 还没存过：建一份空的，起草就从种子起
                current = await self.repo.create_workdraft(
                    request_id=request.id,
                    owner_subject=request.owner_subject,
                    body=empty_body(),
                )
            rounds = await self.repo.list_incubations(request_id=request.id)
            if any(
                r.workdraft_id == current.id and r.status in ACTIVE_ROUNDS
                for r in rounds
            ):
                raise _conflict(
                    "A round of this workdraft is still running",
                    "incubation_running",
                )
            if selection_context is not None:
                if current.revision != selection_revision:
                    raise _conflict("Workdraft changed", "workdraft_revision")
                if action == "revise":
                    previous = next(
                        (
                            r.handback["selection"]
                            for r in sorted(rounds, key=lambda r: r.round, reverse=True)
                            if r.workdraft_revision == current.revision
                            and r.handback
                            and r.handback.get("selection")
                            and (
                                r.handback["selection"].get("tree")
                                or all(
                                    r.seed.get("selection_context", {}).get(key, {})
                                    == selection_context.get(key, {})
                                    for key in ("methods", "instructions")
                                )
                            )
                        ),
                        None,
                    )
                    if previous:
                        selection_context["previous"] = previous
                    if node_edit:
                        nodes = ((previous or {}).get("tree") or {}).get("nodes", [])
                        if not any(n["id"] == node_edit.node for n in nodes):
                            raise _conflict(
                                "The planning goal changed", "workdraft_revision"
                            )
                        if node_edit.method and not any(
                            e["reference"] == node_edit.method.model_dump(mode="json")
                            for e in selection_context["methods"].values()
                        ):
                            raise _conflict(
                                "The chosen version is no longer authorized",
                                "selection_candidate",
                            )
                        selection_context["edit"] = node_edit.model_dump(mode="json")
            body = parse_body(current.body)
            if body.formal_method is not None and not (
                current.draft_contract and selection_context
            ):
                raise BadRequestError(
                    "Formal definitions use formal method validation",
                    code="formal_method_requires_validation",
                )
            if step_id is not None and step_id not in {s.id for s in body.steps}:
                raise BadRequestError("No such step", code="step_not_found")
            fresh = await self.repo.get_request(request.id)
            assert fresh is not None
            version = await self.repo.get_version(fresh.id, fresh.latest_version)
            assert version is not None
            kind, text = seed_of(version.idea)
            if not text.strip():
                raise BadRequestError("The idea is empty", code="seed_empty")
            answered = sorted(
                await self._answers(fresh, platform_grant_id),
                key=lambda q: (
                    q.answered_at.isoformat() if q.answered_at else q.asked_at,
                    str(q.id),
                ),
            )[-200:]
            incubation_id = uuid.uuid4()
            run_id = f"knowlab-incubation-{incubation_id}"
            try:
                sent = IncubationRequestV1.model_validate(
                    {
                        "contract": CONTRACT,
                        "incubation_id": run_id,
                        "owner_subject": owner_subject,
                        "action": action,
                        "instruction": instruction,
                        "step_id": step_id,
                        "seed": {"kind": kind, "text": text},
                        "workdraft": {
                            "body": current.body,
                            "sources": {
                                path: {"kind": src.get("kind"), "ref": src.get("ref")}
                                for path, src in current.sources.items()
                                if isinstance(src, dict)
                            },
                        },
                        **(
                            {"selection_context": selection_context}
                            if selection_context is not None
                            else {}
                        ),
                        "answers": [
                            {
                                "id": str(q.id),
                                "question": q.text,
                                "proposal": q.proposal or "",
                                "answer": answer_text(q),
                            }
                            for q in answered
                        ],
                        # 作者挑的数据的格式：挑的时候凭本人令牌取下记在工作稿上
                        # （knowbot_library.pick），只给格式不给内容
                        "data_formats": [
                            current.data_formats[pick]
                            for pick in body.data_picks
                            if isinstance(current.data_formats.get(pick), dict)
                        ],
                        **({"test_report": report} if report is not None else {}),
                        "budget": {"limit": budget_limit},
                        "timeout_seconds": timeout_seconds,
                        "runner": {"kind": "user", **runner},
                    }
                )
            except ValidationError as exc:
                where = sorted(
                    {".".join(str(p) for p in e["loc"]) for e in exc.errors()}
                )
                raise BadRequestError(
                    "This round cannot be sent: " + ", ".join(where[:8]),
                    code="incubation_invalid",
                ) from None
            record = await self.repo.create_incubation(
                IncubationRecord(
                    id=incubation_id,
                    request_id=fresh.id,
                    workdraft_id=current.id,
                    owner_subject=owner_subject,
                    round=max((r.round for r in rounds), default=0) + 1,
                    action=action,
                    instruction=instruction,
                    step_id=step_id,
                    status="queued",
                    run_id=run_id,
                    budget_limit=budget_limit,
                    timeout_seconds=timeout_seconds,
                    environment_id=runner["environment_id"],
                    workspace_root=runner["workspace_root"],
                    request_version=version.version,
                    seed={
                        "kind": kind,
                        "text": text,
                        **(
                            {"selection_context": selection_context}
                            if selection_context is not None
                            else {}
                        ),
                    },
                    workdraft_revision=current.revision,
                    answer_ids=[str(q.id) for q in answered],
                    started_at=self.now(),
                    mode=mode,
                    platform_grant_id=platform_grant_id,
                )
            )
        try:
            result = await self.incubator.start(sent)
        except AppException as exc:
            if 400 <= exc.status_code < 500 and exc.status_code not in (408, 409, 429):
                await self._end(record.id, f"start failed: {exc.code}")
                raise
            async with self.repo.transaction():
                active = await self.repo.get_incubation(record.id, for_update=True)
                if active and active.status == "queued" and not active.task_id:
                    await self.repo.update_incubation(
                        record.id, error="dispatch_unconfirmed"
                    )
            await self._refresh_record(record)
            found = await self.repo.get_incubation(record.id)
            if found is None or found.error in (
                "dispatch_unconfirmed",
                "dispatch_not_found",
            ):
                raise
            return found
        await self._take(record.id, result)
        found = await self.repo.get_incubation(record.id)
        assert found is not None
        return found

    async def _latest_test(self, request: RequestRecord) -> dict[str, Any]:
        """最近一次有结论（通过或没通过）的测试的报告（契约 LatestTest）：每条用例的
        测试问题、每一步过没过与为什么、期望核没核上（不带期望值）。"""
        finished: list[TestRecord] = [
            t
            for t in await self.repo.list_tests(request_ids=[request.id])
            if t.status in ("passed", "failed") and t.report
        ]
        if not finished:
            raise _conflict(
                "This knowbot has no finished test yet", "test_report_missing"
            )
        test = max(finished, key=lambda t: t.number)
        draft = await self.repo.get_draft(test.draft_id)
        version = (
            None
            if draft is None
            else await self.repo.get_version(request.id, draft.request_version)
        )
        given = {str(c.get("case_id")): c for c in (version.cases if version else [])}
        cases = []
        for case in (test.report or {}).get("cases") or []:
            asked = given.get(str(case.get("case_id"))) or {}
            question = str((asked.get("input") or {}).get("question") or "")
            wanted = list(asked.get("expectations") or [])
            cases.append(
                {
                    "case_id": case.get("case_id"),
                    "question": question or "—",
                    "status": case.get("status"),
                    "steps": [
                        {
                            "step_id": step.get("step_id"),
                            "accepted": step.get("accepted"),
                            "failed_checks": list(step.get("failed_checks") or []),
                            "details": list(step.get("details") or []),
                        }
                        for step in case.get("steps") or []
                    ],
                    "expectations": [
                        {
                            "artifact": e.get("artifact"),
                            "path": e.get("path"),
                            "kind": e.get("kind"),
                            "row": e.get("row"),
                            "passed": bool(passed),
                        }
                        for e, passed in zip(
                            wanted, case.get("expectations") or [], strict=False
                        )
                        if isinstance(e, dict)
                    ],
                    "note": case.get("note"),
                }
            )
        return {
            "number": test.number,
            "draft_version": draft_label(draft.version, draft.revision)
            if draft
            else "—",
            "status": test.status,
            "cases": cases,
        }

    async def _refresh_record(self, record: IncubationRecord) -> None:
        try:
            result = await self.incubator.status(record.run_id)
        except AppException as exc:
            if exc.status_code in (404, 410):
                async with self.repo.transaction():
                    current = await self.repo.get_incubation(record.id, for_update=True)
                    if (
                        current
                        and current.status == "queued"
                        and current.error == "dispatch_unconfirmed"
                    ):
                        await self.repo.update_incubation(
                            record.id,
                            status="failed",
                            error="dispatch_not_found",
                            finished_at=self.now(),
                        )
                        return
            raise
        await self._take(record.id, result)

    async def refresh_active(self) -> int:
        """后台定时刷新（第 8.2 节第 5 条「同测试的轮询」，作者不开页面也更新）：没结束
        的每一轮问一次运行方，成了的存交回、核出处、缺口进待办。一轮出错记一条日志，
        不挡别的。回刷新了几轮。"""
        done = 0
        rounds = await self.repo.list_incubations(statuses=ACTIVE_ROUNDS)
        for record in rounds[:REFRESH_BATCH]:
            try:
                await self._refresh_record(record)
            except AppException as exc:
                log.warning(
                    "incubation round not refreshed incubation=%s code=%s",
                    record.id,
                    exc.code,
                )
                continue
            done += 1
        return done

    async def operator_start(
        self,
        request_id: str,
        *,
        action: str,
        instruction: str | None = None,
        step_id: str | None = None,
    ) -> IncubationRecord:
        """平台孵化时运营发起一轮（专家孵化方案第十二节）：仍在作者的账号下、作者上次用的
        电脑上、用作者的 key 跑（decisions ⑯），上限是作者请平台孵化时设的；记平台模式。
        建议照旧直接给作者处理，运营看得到、可以改成自己的提议再交。"""
        request = await self.repo.get_request(parse_id(request_id, "request"))
        grant = (
            None
            if request is None
            else live_incubation(await self.repo.list_grants([request.id]), self.now())
        )
        if request is None or grant is None or grant.status != "active":
            raise NotFoundError("No such request", code="request_not_found")
        return await self.start(
            request.owner_subject,
            request_id,
            action=action,
            instruction=instruction,
            step_id=step_id,
            platform_grant_id=grant.id,
            budget_limit=None,
        )

    async def operator_rounds(
        self, request_id: str, *, before: int | None = None, limit: int = 20
    ) -> Sequence[IncubationRecord]:
        """孵化授权已生效时运营看的各轮：只有平台模式的（作者自助的那几轮看不到）。"""
        request = await self.repo.get_request(parse_id(request_id, "request"))
        grant = (
            None
            if request is None
            else live_incubation(await self.repo.list_grants([request.id]), self.now())
        )
        if request is None or grant is None or grant.status != "active":
            raise NotFoundError("No such request", code="request_not_found")
        return [
            row
            for row in await self.repo.list_incubations(
                request_id=request.id,
                mode="platform",
                before=before,
                latest_limit=limit,
            )
            if row.platform_grant_id == grant.id
        ]

    async def gaps_for_rounds(
        self, records: Sequence[IncubationRecord]
    ) -> dict[uuid.UUID, list[QuestionRecord]]:
        grouped: dict[uuid.UUID, list[QuestionRecord]] = {r.id: [] for r in records}
        if grouped:
            for gap in await self.repo.list_gaps(incubation_ids=grouped.keys()):
                if gap.incubation_id is not None and gap.incubation_id in grouped:
                    grouped[gap.incubation_id].append(gap)
        return grouped

    async def _end(self, incubation_id: uuid.UUID, error: str) -> None:
        async with self.repo.transaction():
            record = await self.repo.get_incubation(incubation_id, for_update=True)
            if record is None or record.status not in ACTIVE_ROUNDS:
                return
            await self.repo.update_incubation(
                record.id, status="failed", error=error, finished_at=self.now()
            )

    # ---------- 取回、取消 ----------
    async def _take(self, incubation_id: uuid.UUID, result: IncubationResultV1) -> None:
        """记下运行方说的：状态、花费、委托号、在等什么；成了的存交回、核出处、缺口进问题
        表。已经结束了的不再改（旧结果不算数）。"""
        async with self.repo.transaction():
            record = await self.repo.get_incubation(incubation_id, for_update=True)
            if record is None or record.status not in ACTIVE_ROUNDS:
                return
            if result.incubation_id != record.run_id:
                return
            changes: dict[str, Any] = {
                "status": result.status,
                "waiting_for": result.waiting_for,
                "error": result.error,
            }
            if result.cost is not None:
                changes["spent"] = result.cost.spent
            if result.task_id is not None:
                changes["task_id"] = result.task_id
            if result.final:
                changes["finished_at"] = self.now()
            if record.mode == "platform":
                grant = live_incubation(
                    await self.repo.list_grants([record.request_id]), self.now()
                )
                if (
                    not grant
                    or grant.status != "active"
                    or record.platform_grant_id != grant.id
                ):
                    # Retain the execution receipt and actual metering. Do not accept
                    # suggestions or questions under a withdrawn or different grant.
                    await self.repo.update_incubation(record.id, **changes)
                    return
            handback = result.handback
            if handback is not None and (
                bool(record.seed.get("selection_context"))
                != (handback.selection is not None)
                or (
                    handback.selection
                    and (
                        handback.gaps
                        or handback.suggestions
                        or handback.sources
                        or handback.self_check
                    )
                )
            ):
                await self.repo.update_incubation(
                    record.id,
                    **{
                        **changes,
                        "status": "failed",
                        "error": "selection_response_invalid",
                    },
                )
                return
            if handback is not None:
                changes["handback"] = handback.model_dump(mode="json")
                version = await self.repo.get_version(
                    record.request_id, record.request_version
                )
                author_texts = None
                if record.seed.get("kind") == "six_questions":
                    author_texts = (
                        tuple((version.idea.get("answers") or {}).values())
                        if version
                        else ()
                    )
                changes["review"] = review(
                    handback,
                    seed_text=str(record.seed.get("text") or ""),
                    author_texts=author_texts,
                    answer_ids=set(record.answer_ids),
                )
            await self.repo.update_incubation(record.id, **changes)
            if handback is not None and handback.gaps:
                asked = (result.finished_at or self.now().isoformat())[:40]
                await self.repo.add_gaps(
                    record,
                    [
                        {
                            "question_id": g.id,
                            "text": g.question,
                            "proposal": g.proposal,
                            "options": [
                                {"id": f"o{n}", "label": label}
                                for n, label in enumerate(g.options, start=1)
                            ],
                            "asked_at": asked,
                        }
                        for g in handback.gaps
                    ],
                )

    async def refresh(
        self, owner_subject: str, request_id: str, incubation_id: str
    ) -> IncubationRecord:
        """页面轮询：没结束的问一次运行方。"""
        _, record = await self.mine(owner_subject, request_id, incubation_id)
        if record.status in ACTIVE_ROUNDS:
            await self._refresh_record(record)
        found = await self.repo.get_incubation(record.id)
        assert found is not None
        return found

    async def cancel(
        self, owner_subject: str, request_id: str, incubation_id: str
    ) -> IncubationRecord:
        """取消没结束的一轮；结束了的照原样。"""
        _, record = await self.mine(owner_subject, request_id, incubation_id)
        if record.status in ACTIVE_ROUNDS:
            await self._take(record.id, await self.incubator.cancel(record.run_id))
        found = await self.repo.get_incubation(record.id)
        assert found is not None
        return found

    # ---------- 接受建议 ----------
    async def decide(
        self,
        owner_subject: str,
        request_id: str,
        incubation_id: str,
        suggestion_id: str,
        *,
        action: str,
        revision: int | None = None,
        value: Any = None,
    ) -> tuple[WorkdraftRecord | None, IncubationRecord]:
        """对一条建议：accept 原样接受、accept_edited 改了再接受（value 是改后的）、
        reject 不要。回（工作稿，这一轮）；不要的不碰工作稿，工作稿回 None。"""
        request, record = await self.mine(owner_subject, request_id, incubation_id)
        if record.status != "succeeded":
            raise _conflict("This round handed nothing back", "incubation_state")
        suggestion = _suggestion(record, suggestion_id)
        if action == "accept_edited" and (
            suggestion.op in ("remove", "move")
            and value is None
            or value is not None
            and value == suggestion.value
        ):
            action = "accept"
        if action not in ("accept", "accept_edited", "reject"):
            raise BadRequestError("Unknown action", code="decision_invalid")
        stored: WorkdraftRecord | None = None
        async with self.repo.transaction():
            await self.repo.lock_request(request.id)
            fresh = await self.repo.get_incubation(record.id, for_update=True)
            assert fresh is not None
            if suggestion.id in fresh.decisions:
                raise _conflict(
                    "This suggestion was already decided", "suggestion_decided"
                )
            records: list[str] = []
            if action != "reject":
                if revision is None:
                    raise BadRequestError(
                        "Say which revision you read", code="workdraft_invalid"
                    )
                stored, records = await self._apply(
                    request, fresh, suggestion, action, revision, value
                )
            decisions = dict(fresh.decisions)
            decisions[suggestion.id] = {
                "state": "accepted"
                if action == "accept"
                else ("accepted_edited" if action == "accept_edited" else "rejected"),
                "at": self.now().isoformat(),
                "records": records,
            }
            await self.repo.update_incubation(fresh.id, decisions=decisions)
        found = await self.repo.get_incubation(record.id)
        assert found is not None
        return stored, found

    async def _apply(
        self,
        request: RequestRecord,
        record: IncubationRecord,
        suggestion: Suggestion,
        action: str,
        revision: int,
        value: Any,
    ) -> tuple[WorkdraftRecord, list[str]]:
        current = await self.workdrafts.locked(request, revision)
        body, sources, made = await self._apply_to(
            current,
            parse_body(current.body),
            dict(current.sources),
            record,
            suggestion,
            action,
            value,
        )
        return await self.workdrafts.store(current, body, sources), made

    async def _apply_to(
        self,
        current: WorkdraftRecord,
        start: WorkdraftBody,
        start_sources: dict[str, Any],
        record: IncubationRecord,
        suggestion: Suggestion,
        action: str,
        value: Any,
    ) -> tuple[WorkdraftBody, dict[str, Any], list[str]]:
        """把一条建议放到 start 这一份上（还没存）：回改后的格子、出处与记下的记录。"""
        checked = (record.review or {}).get(suggestion.id) or {}
        if action == "accept" and not checked.get("verified"):
            raise _conflict(
                "Its source does not check out: edit it, then accept",
                "suggestion_unverified",
            )
        if action == "accept_edited":
            if suggestion.op in ("set", "add") and value is None:
                raise BadRequestError(
                    "Give the edited value", code="suggestion_value_missing"
                )
            if suggestion.op == "remove":
                value = None
            elif suggestion.op == "move" and value is None:
                value = suggestion.value
        else:
            value = suggestion.value
        try:
            doc = apply_suggestion(
                start.model_dump(mode="json"), suggestion.path, suggestion.op, value
            )
        except ValueError as exc:
            raise BadRequestError(
                f"Cannot apply it to the workdraft: {exc}"[:500],
                code="suggestion_not_applicable",
            ) from None
        body = parse_body(doc)
        before, after = cells(start), cells(body)
        sources = {p: s for p, s in start_sources.items() if p in after}
        handback = Handback.model_validate(record.handback or {})
        rows = related(handback.sources, suggestion.path)
        suggested = {}
        if action == "accept_edited":
            try:
                suggested = cells(
                    parse_body(
                        apply_suggestion(
                            start.model_dump(mode="json"),
                            suggestion.path,
                            suggestion.op,
                            suggestion.value,
                        )
                    )
                )
            except (ValueError, BadRequestError):
                pass
        pending_entries: list[dict[str, Any]] = []
        for path, text in after.items():
            if before.get(path) == text and path in sources:
                continue
            if action == "accept_edited" and suggested.get(path) != text:
                pending_entries.append(
                    {
                        "kind": "edit",
                        "path": path,
                        "text": text,
                        "source_kind": "user_text",
                        "explicit_ref": None,
                        "suggestion_ref": f"{record.id}:{suggestion.id}",
                    }
                )
                continue
            if action == "accept_edited" and not checked.get("verified"):
                raise _conflict(
                    "The unchanged field still has unverified provenance",
                    "suggestion_unverified",
                )
            row = source_of(rows, path)
            explicit_ref: str | None = None
            if row is not None and row.kind == "idea":
                ref = idea_ref(
                    record.request_version,
                    str(record.seed.get("text") or ""),
                    row.quote or "",
                )
                if ref is None:  # 核过了才到这里；对不上就当没核过
                    raise _conflict(
                        "Its source does not check out: edit it, then accept",
                        "suggestion_unverified",
                    )
                source_kind = "user_text"
                explicit_ref = ref
            elif row is not None and row.kind == "answer":
                source_kind = "user_confirmed"
                explicit_ref = f"question:{row.ref}"
            else:
                source_kind = "user_confirmed"
                explicit_ref = None

            pending_entries.append(
                {
                    "kind": "accept",
                    "path": path,
                    "text": text,
                    "source_kind": source_kind,
                    "explicit_ref": explicit_ref,
                    "suggestion_ref": f"{record.id}:{suggestion.id}",
                }
            )

        made: list[str] = []
        for item in pending_entries:
            entry = await self.repo.add_workdraft_entry(
                workdraft_id=current.id,
                kind=item["kind"],
                actor_subject=record.owner_subject,
                actor_role=AUTHOR,
                path=item["path"],
                text=item["text"],
                suggestion_ref=item.get("suggestion_ref"),
            )
            made.append(str(entry.id))
            if item.get("explicit_ref"):
                sources[item["path"]] = {
                    "kind": item["source_kind"],
                    "ref": item["explicit_ref"],
                }
            else:
                sources[item["path"]] = {
                    "kind": item["source_kind"],
                    "ref": f"record:{entry.id}",
                }
        return body, sources, made

    async def accept_step(
        self,
        owner_subject: str,
        request_id: str,
        incubation_id: str,
        step_id: str,
        *,
        revision: int,
    ) -> tuple[WorkdraftRecord, IncubationRecord, list[str], list[dict[str, str]]]:
        """一键接受一步的全部建议（第 8.3 节）：这一轮里落在这一步上（整步、它的格子，
        含加这一步）、还没处理的建议，按交回的次序逐条原样接受，出处同逐条接受。出处
        核不上的（只能改了再接受）、放不上去的跳过、照旧待处理；一条都没接受上不改工作稿。
        回（工作稿，这一轮，接受了的，跳过的 {id, code}）。"""
        request, record = await self.mine(owner_subject, request_id, incubation_id)
        if record.status != "succeeded":
            raise _conflict("This round handed nothing back", "incubation_state")
        here = f"steps/{step_id}"
        accepted: list[str] = []
        skipped: list[dict[str, str]] = []
        async with self.repo.transaction():
            await self.repo.lock_request(request.id)
            fresh = await self.repo.get_incubation(record.id, for_update=True)
            assert fresh is not None
            current = await self.workdrafts.locked(request, revision)
            body = parse_body(current.body)
            sources: dict[str, Any] = dict(current.sources)
            decisions = dict(fresh.decisions)
            handback = Handback.model_validate(fresh.handback or {})
            for suggestion in handback.suggestions:
                if suggestion.id in decisions or not (
                    suggestion.path == here or suggestion.path.startswith(here + "/")
                ):
                    continue
                if not ((fresh.review or {}).get(suggestion.id) or {}).get("verified"):
                    skipped.append(
                        {"id": suggestion.id, "code": "suggestion_unverified"}
                    )
                    continue
                try:
                    body, sources, made = await self._apply_to(
                        current, body, sources, fresh, suggestion, "accept", None
                    )
                except AppException as exc:
                    skipped.append({"id": suggestion.id, "code": exc.code})
                    continue
                decisions[suggestion.id] = {
                    "state": "accepted",
                    "at": self.now().isoformat(),
                    "records": made,
                }
                accepted.append(suggestion.id)
            stored = current
            if accepted:
                stored = await self.workdrafts.store(current, body, sources)
                await self.repo.update_incubation(fresh.id, decisions=decisions)
        found = await self.repo.get_incubation(record.id)
        assert found is not None
        return stored, found, accepted, skipped
