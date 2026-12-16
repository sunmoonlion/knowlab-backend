"""代测人员只能看执行许可的等待进度，作者回原试跑决定。
普通澄清仍按当前归属办理。原生许可不走普通答案的保存、转交和补发。
"""

from __future__ import annotations

import copy
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from app.application.errors.exceptions import (
    AppException,
    BadRequestError,
    ConcurrencyConflictError,
    NotFoundError,
)
from app.application.ports.knowbots import (
    DraftRecord,
    KnowbaseDeliveryClient,
    KnowlabRepository,
    QuestionRecord,
    RequestRecord,
    RuntimeTestClient,
    TestRecord,
)
from app.application.services.knowbot_grants import process_live
from app.domain.knowbots.drafts import ask_before_source, case_question_digest
from app.domain.knowbots.lifecycle import ACTIVE_TESTS
from app.domain.knowbots.test_run import (
    CONTRACT,
    Answer,
    AnswersV1,
    AuthorPermissionDecision,
    TrialPermission,
    TrialPermissionDecision,
)


@dataclass(frozen=True)
class AnswerIn:
    option_id: str | None = None
    text: str | None = None


PROPOSAL = "proposal"


def _parse(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except (ValueError, TypeError) as exc:
        raise NotFoundError("No such question", code="question_not_found") from exc


def _conflict(message: str, code: str) -> ConcurrencyConflictError:
    return ConcurrencyConflictError(message, code=code)


def _platform(test: TestRecord, draft: DraftRecord) -> bool:
    """平台测试、测的是平台孵化的准专家：运营看得到的（SDD 0046 第四节）。"""
    return test.mode == "platform" and draft.mode == "platform"


def _check(question: QuestionRecord, given: AnswerIn) -> dict[str, Any]:
    if question.kind == "tool_approval":
        raise _conflict("Approval requires the original permission", "question_kind")
    answer: dict[str, Any] = {}
    allowed = {o.get("id") for o in question.options}
    if question.kind == "gap" and question.proposal:
        allowed.add(PROPOSAL)  # 缺口可以答「按提议」
    if given.option_id is not None:
        if given.option_id not in allowed:
            raise BadRequestError("No such option", code="answer_invalid")
        answer["option_id"] = given.option_id
    text = (given.text or "").strip()
    if text:
        if not question.allow_free_text and not answer:
            raise BadRequestError("Pick one of the options", code="answer_invalid")
        if len(text) > 4000:
            raise BadRequestError("The answer is too long", code="answer_invalid")
        answer["text"] = text
    if not answer:
        raise BadRequestError("The answer is empty", code="answer_invalid")
    return answer


class KnowbotQuestionService:
    def __init__(
        self,
        repo: KnowlabRepository,
        runtimes: RuntimeTestClient,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        knowbase: KnowbaseDeliveryClient | None = None,
    ) -> None:
        self.knowbase = knowbase
        self.repo = repo
        self.runtimes = runtimes
        self.now = now

    async def _with_context(
        self, question: QuestionRecord
    ) -> tuple[QuestionRecord, DraftRecord, RequestRecord]:
        assert question.draft_id is not None  # 测试中的问题都挂在准专家上
        draft = await self.repo.get_draft(question.draft_id)
        assert draft is not None
        request = await self.repo.get_request(draft.request_id)
        assert request is not None
        return question, draft, request

    async def _rerun_live(self, test: TestRecord, owner: str) -> bool:
        rows = [
            d
            for d in await self.repo.list_deliveries([test.request_id])
            if d.rerun_test_id == test.id
        ]
        if len(rows) != 1:
            return False
        for kind in ("review", "rerun"):
            if not await process_live(self.knowbase, rows[0], owner, kind):
                return False
        return True

    async def _running(self, question: QuestionRecord) -> TestRecord | None:
        """问这个问题的那次测试，还在跑才回。"""
        test = await self.repo.find_test_by_run(question.run_id)
        if (
            test is None
            or test.draft_id != question.draft_id
            or test.status not in ACTIVE_TESTS
        ):
            return None
        return test

    async def _shown_to_operator(self, draft: DraftRecord) -> bool:
        grants = await self.repo.list_grants([draft.request_id])
        now = self.now()
        return any(
            g.kind == "test"
            and g.draft_id == draft.id
            and g.status == "active"
            and g.ended_at is None
            and g.expires_at is not None
            and g.expires_at > now
            for g in grants
        )

    async def _open_questions(
        self,
        *,
        operator: bool = False,
        owner_subject: str | None = None,
        draft_id: uuid.UUID | None = None,
    ) -> list[tuple[QuestionRecord, DraftRecord, RequestRecord, TestRecord]]:
        out = []
        for question in await self.repo.list_questions(
            open_only=True,
            owner_subject=owner_subject,
            include_unsent=operator,
            draft_id=draft_id,
        ):
            test = await self._running(question)
            if test is None:
                continue
            q, draft, request = await self._with_context(question)
            if test.mode == "rerun" and (
                operator or not await self._rerun_live(test, request.owner_subject)
            ):
                continue
            if q.kind == "tool_approval" and not self._waiting_for(test, q):
                continue
            if operator and (
                test.mode != "platform" or not await self._shown_to_operator(draft)
            ):
                continue  # 自助测的或未授权：运营看不到
            out.append((q, draft, request, test))
        return out

    async def _platform_question(self, question: QuestionRecord) -> None:
        """运营只碰平台测试的问题；自助测的与没有的一样（SDD 0046 第四节）。"""
        test = await self.repo.find_test_by_run(question.run_id)
        draft = (
            None
            if question.draft_id is None
            else await self.repo.get_draft(question.draft_id)
        )
        if (
            test is None
            or draft is None
            or test.draft_id != draft.id
            or test.mode != "platform"
            or not await self._shown_to_operator(draft)
        ):
            raise NotFoundError("No such question", code="question_not_found")

        if test.status not in ACTIVE_TESTS:
            raise _conflict("That test is no longer running", "question_stale")

    # ---------- 运营（管理端） ----------
    async def operator_queue(
        self,
        draft_id: uuid.UUID | None = None,
    ) -> list[tuple[QuestionRecord, DraftRecord, RequestRecord]]:
        """运营要处理的：还没回答、没转给用户的；以及转给用户、用户还没答的（只看）。
        只有平台测试的。"""
        return [
            (q, d, r)
            for q, d, r, _ in await self._open_questions(
                operator=True, draft_id=draft_id
            )
        ]

    async def to_user(self, question_id: str) -> None:
        """改派给自己的，转回用户。"""
        async with self.repo.transaction():
            question = await self._open(question_id)
            await self._platform_question(question)
            if question.kind in ("tool_approval", "data"):
                raise _conflict("This question cannot be reassigned", "question_kind")
            if question.route == "user":
                raise _conflict("Already with the user", "question_routed")
            await self.repo.update_question(
                question.id, route="user", route_reason=None
            )

    async def take(self, question_id: str, reason: str) -> None:
        """运营认为这条只是跑法问题：写一句理由，改派给自己答。"""
        reason = (reason or "").strip()
        if not reason or len(reason) > 200:
            raise BadRequestError(
                "Say in one line why this is ours to answer", code="reason_required"
            )
        async with self.repo.transaction():
            question = await self._open(question_id)
            await self._platform_question(question)
            if question.kind in ("tool_approval", "data"):
                raise _conflict("This question cannot be reassigned", "question_kind")
            if question.route != "user":
                raise _conflict("Already ours", "question_taken")
            await self.repo.update_question(
                question.id, route="operator", route_reason=reason
            )

    async def answer_as_operator(
        self, question_id: str, given: AnswerIn
    ) -> QuestionRecord:
        return await self._answer(question_id, given, by="operator", owner=None)

    # ---------- 用户（网页端） ----------
    @staticmethod
    def _waiting_for(test: TestRecord, item: QuestionRecord) -> bool:
        return test.status in ACTIVE_TESTS and any(
            row.get("question_id") == item.question_id and row.get("kind") == item.kind
            for row in (test.report or {}).get("questions", [])
        )

    async def trial_permissions(
        self, owner: str, request_id: str
    ) -> list[dict[str, str | bool | None]]:
        """Retain a lookup for a previous decision without reading the command."""
        request = await self.repo.get_request(_parse(request_id))
        if not request or request.owner_subject != owner:
            raise NotFoundError("No such request", code="request_not_found")
        tests = {
            r.run_id: r for r in await self.repo.list_tests(request_ids=[request.id])
        }
        items: list[dict[str, str | bool | None]] = []
        for draft in await self.repo.list_drafts(request_id=request.id):
            entrusted = None
            for item in await self.repo.list_questions(draft_id=draft.id):
                if item.kind != "tool_approval":
                    continue
                test = tests.get(item.run_id)
                if test is None or test.draft_id != draft.id:
                    continue
                pending = self._waiting_for(test, item)
                if pending and test.mode == "rerun":
                    pending = await self._rerun_live(test, owner)
                if pending and test.mode == "platform":
                    if entrusted is None:
                        entrusted = await self._shown_to_operator(draft)
                    pending = entrusted
                items.append(
                    dict(
                        question_id=str(item.id),
                        case_id=item.case_id,
                        step_id=item.step_id,
                        run_id=item.run_id,
                        pending=pending,
                    )
                )
        return items

    async def permission(
        self,
        owner: str,
        request_id: str,
        question_id: str,
        action: AuthorPermissionDecision | None = None,
    ) -> TrialPermission:
        item = await self.repo.get_question(_parse(question_id))
        if not item or item.kind != "tool_approval":
            raise NotFoundError("No such permission", code="question_not_found")
        _, draft, request = await self._with_context(item)
        if request.id != _parse(request_id) or request.owner_subject != owner:
            raise NotFoundError("No such permission", code="question_not_found")
        test = await self.repo.find_test_by_run(item.run_id)
        if not test or test.draft_id != draft.id or test.request_id != request.id:
            raise NotFoundError("No such permission", code="question_not_found")
        live = self._waiting_for(test, item)
        if live and test.mode == "rerun":
            live = await self._rerun_live(test, owner)
        if live and test.mode == "platform":
            live = await self._shown_to_operator(draft)
        given = None
        if action is not None:
            if (
                not live
                or action.case_id != item.case_id
                or action.run_id != item.run_id
                or str(action.interaction_id) != item.question_id
            ):
                raise _conflict("Trial permission is not current", "question_stale")
            given = TrialPermissionDecision(
                owner_subject=owner,
                **action.model_dump(exclude={"run_id", "interaction_id"}),
            )
        value = await self.runtimes.permission(
            request.runtime, item.run_id, item.question_id, owner, given
        )
        if (
            value.case_id != item.case_id
            or value.run_id != item.run_id
            or str(value.interaction_id) != item.question_id
            or (value.decision is None and not live)
            or (
                given is not None
                and (
                    value.decision != given.decision
                    or value.target_state_version != given.target_state_version
                    or value.subject_digest != given.subject_digest
                )
            )
        ):
            raise _conflict("Verify the original permission", "question_stale")
        return value

    async def user_queue(
        self, owner_subject: str
    ) -> list[tuple[QuestionRecord, DraftRecord | None, RequestRecord]]:
        """转给我的普通问题和孵化缺口。"""
        found: list[tuple[QuestionRecord, DraftRecord | None, RequestRecord]] = [
            (q, draft, request)
            for q, draft, request, test in await self._open_questions(
                owner_subject=owner_subject
            )
            if request.owner_subject == owner_subject and q.route == "user"
        ]
        requests = {
            r.id: r for r in await self.repo.list_requests_for_owner(owner_subject)
        }
        if requests:
            for q in await self.repo.list_gaps(
                request_ids=list(requests), open_only=True
            ):
                if q.request_id is not None and q.request_id in requests:
                    found.append((q, None, requests[q.request_id]))
        return found

    async def answer_as_user(
        self, owner_subject: str, question_id: str, given: AnswerIn
    ) -> QuestionRecord:
        return await self._answer(question_id, given, by="user", owner=owner_subject)

    async def answered(self, request_id: uuid.UUID) -> Sequence[QuestionRecord]:
        """这个创意平台测试中答过的问题（管理端孵化下一位准专家时看：只有用户答的记进
        规则出处，运营答的另看，带改派理由）。自助测的运营看不到（SDD 0046 第四节）。"""
        out: list[QuestionRecord] = []
        for draft in await self.repo.list_drafts(request_id=request_id):
            if draft.mode != "platform":
                continue
            for q in await self.repo.list_questions(draft_id=draft.id):
                if q.answer is None:
                    continue
                test = await self.repo.find_test_by_run(q.run_id)
                if test is not None and _platform(test, draft):
                    out.append(q)
        return out

    async def answered_by_user(self, owner_subject: str) -> list[QuestionRecord]:
        """这个用户答过的问题与孵化缺口（审核栏里的记录），新答的在前。"""
        out: list[QuestionRecord] = []
        requests = await self.repo.list_requests_for_owner(owner_subject)
        for request in requests:
            for draft in await self.repo.list_drafts(request_id=request.id):
                out += [
                    q
                    for q in await self.repo.list_questions(draft_id=draft.id)
                    if q.answered_by == "user"
                ]
        if requests:
            out += [
                q
                for q in await self.repo.list_gaps(request_ids=[r.id for r in requests])
                if q.answered_by == "user"
            ]
        return sorted(
            out,
            key=lambda q: q.answered_at or datetime.min.replace(tzinfo=UTC),
            reverse=True,
        )

    # ---------- 共用 ----------
    async def _open(self, question_id: str) -> QuestionRecord:
        question = await self.repo.get_question(_parse(question_id), for_update=True)
        if question is None:
            raise NotFoundError("No such question", code="question_not_found")
        if question.answer is not None:
            raise _conflict("Already answered", "question_answered")
        return question

    async def _answer_gap(
        self, question_id: uuid.UUID, given: AnswerIn, *, owner: str
    ) -> QuestionRecord:
        """作者答自己的孵化缺口：只记下，不送运行方。"""
        async with self.repo.transaction():
            question = await self._open(str(question_id))
            request = (
                None
                if question.request_id is None
                else await self.repo.get_request(question.request_id)
            )
            if request is None or request.owner_subject != owner:
                raise NotFoundError("No such question", code="question_not_found")
            answer = _check(question, given)
            await self.repo.update_question(
                question.id, answer=answer, answered_by="user", answered_at=self.now()
            )
        found = await self.repo.get_question(question_id)
        assert found is not None
        return found

    async def _answer(
        self, question_id: str, given: AnswerIn, *, by: str, owner: str | None
    ) -> QuestionRecord:
        peek = await self.repo.get_question(_parse(question_id))
        if peek is not None and peek.kind == "gap":
            # 缺口只归作者本人：运营答不了，与没有的一样
            if by != "user" or owner is None:
                raise NotFoundError("No such question", code="question_not_found")
            return await self._answer_gap(peek.id, given, owner=owner)
        async with self.repo.transaction():
            question = await self._open(question_id)
            _, draft, request = await self._with_context(question)
            if by == "user":
                # 只答本人可办理的普通问题。
                test = await self.repo.find_test_by_run(question.run_id)
                if (
                    request.owner_subject != owner
                    or test is None
                    or question.route != "user"
                    or (
                        test.mode == "rerun"
                        and not await self._rerun_live(test, request.owner_subject)
                    )
                ):
                    raise NotFoundError("No such question", code="question_not_found")
            else:
                await self._platform_question(question)
                if question.route == "user":
                    raise _conflict(
                        "This question is the user's to answer", "question_routed"
                    )
            if await self._running(question) is None:
                raise _conflict("That test is no longer running", "question_stale")
            answer = _check(question, given)
            await self.repo.update_question(
                question.id, answer=answer, answered_by=by, answered_at=self.now()
            )
            # 只有用户答的才算他确认过：运营答的不记，重测还会问
            if by == "user" and question.kind == "ask_before" and question.key:
                await self._remember(request, draft, question, answer)
        await self._send(question.run_id, request, [question.id])
        found = await self.repo.get_question(question.id)
        assert found is not None
        return found

    async def _remember(
        self,
        request: RequestRecord,
        draft: DraftRecord,
        question: QuestionRecord,
        answer: dict[str, Any],
    ) -> None:
        """开步前的提问记进这个创意答过的开步前提问：开跑时并进用例，重测不再问。

        按用例编号记，连同那条用例当时问的是哪一句（摘要）：以后编号换了位置、问题改了字，
        旧答案就不套上去（Fable 评审 P1-6）。先锁名称再读再写，两问同时答不丢一个。
        """
        value = answer.get("text") or answer.get("option_id")
        if not value or not question.key:
            return
        version = await self.repo.get_version(request.id, draft.request_version)
        case = next(
            (
                c
                for c in (version.cases if version else [])
                if str(c.get("case_id")) == question.case_id
            ),
            None,
        )
        if case is None:
            return
        digest = case_question_digest(case)
        await self.repo.lock_request(request.id)
        fresh = await self.repo.get_request(request.id)
        answers = copy.deepcopy(fresh.case_answers if fresh else {})
        entry = answers.get(question.case_id)
        if not isinstance(entry, dict) or entry.get("question") != digest:
            entry = {"question": digest, "answers": {}}
        entry.setdefault("sources", {})[question.key] = ask_before_source(
            draft.manifest, question.key, str(draft.id)
        )
        entry["answers"][question.key] = value
        answers[question.case_id] = entry
        await self.repo.set_case_answers(request.id, answers)

    async def _send(
        self, run_id: str, request: RequestRecord, ids: list[uuid.UUID]
    ) -> None:
        questions = [q for q in [await self.repo.get_question(i) for i in ids] if q]
        ready = [
            q
            for q in questions
            if q.kind != "tool_approval" and q.answer is not None and q.sent_at is None
        ]
        if not ready:
            return
        test = await self.repo.find_test_by_run(run_id)
        if (
            test
            and test.mode == "rerun"
            and not await self._rerun_live(test, request.owner_subject)
        ):
            return
        body = AnswersV1(
            contract=CONTRACT,
            answers=tuple(
                Answer(
                    question_id=q.question_id,
                    answered_by=q.answered_by,  # type: ignore[arg-type]
                    **q.answer,  # type: ignore[arg-type]
                )
                for q in ready
            ),
        )
        try:
            await self.runtimes.answer(request.runtime, run_id, body)
        except AppException as exc:
            async with self.repo.transaction():
                for q in ready:
                    await self.repo.update_question(
                        q.id, last_error=f"send failed: {exc.code}"
                    )
            return
        async with self.repo.transaction():
            for q in ready:
                await self.repo.update_question(
                    q.id, sent_at=self.now(), last_error=None
                )

    async def deliver(
        self, run_id: str, request: RequestRecord, ids: list[uuid.UUID]
    ) -> None:
        """把答好的送运行方（测试数据的回答也走这里）；送不到下次刷新补送。"""
        await self._send(run_id, request, ids)

    async def resend(self, test: TestRecord, request: RequestRecord) -> None:
        """刷新前补送这次测试答过但没送到运行方的答案。"""
        pending = [
            q.id
            for q in await self.repo.list_questions(draft_id=test.draft_id)
            if q.answer is not None and q.sent_at is None and q.run_id == test.run_id
        ]
        await self._send(test.run_id, request, pending)
