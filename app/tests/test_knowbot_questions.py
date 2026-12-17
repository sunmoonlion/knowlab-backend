"""有人值守的测试（SDD 0027 §3.4）。

问题记下、谁来答、交回运行方、记下答过的开步前提问、等人不计超时；测试结束了的问题
不再列、不能答。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from app.application.errors.exceptions import (
    BadRequestError,
    ConcurrencyConflictError,
    NotFoundError,
)
from app.application.services.knowbot_questions import AnswerIn, KnowbotQuestionService
from app.application.services.knowbot_service import (
    KnowbotCreationService,
    cases_for_test,
)
from app.domain.knowbots.drafts import ask_before_source, case_question_digest
from app.domain.knowbots.test_run import (
    CONTRACT,
    Answer,
    AuthorPermissionDecision,
    RunResultV1,
)
from tests.knowbot_fakes import (
    COMPUTER,
    COMPUTER_ROOT,
    OWNER,
    FakeRuntime,
    MemoryKnowlab,
    accepted_request,
    entrusted_draft,
    manifest,
    own_computer,
    result,
    waiting,
)


class Clock:
    def __init__(self) -> None:
        self.at = datetime(2026, 10, 17, 1, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.at


@pytest.fixture
async def testing():
    repo, runtime, clock = MemoryKnowlab(), FakeRuntime(), Clock()
    own_computer(repo)  # 平台测试在作者的电脑上跑（decisions ⑯）
    asks = KnowbotQuestionService(repo, runtime, now=clock)
    svc = KnowbotCreationService(repo, runtime, now=clock, on_refresh=asks.resend)
    request = await accepted_request(svc)
    draft = await entrusted_draft(svc, str(request.id), manifest())
    await svc.review_rules(str(draft.id), "admin-1")
    run = await svc.start_test(str(draft.id), budget_limit="20", timeout_seconds=600)
    runtime.results[run.run_id] = waiting(run.run_id)
    await svc.refresh(str(run.id))
    by_key = {q.question_id: q for q in repo.questions.values()}
    return svc, asks, repo, runtime, clock, draft, run, by_key


async def test_waiting_questions_are_recorded_once(testing) -> None:
    svc, asks, repo, _, _, draft, run, by_key = testing
    assert set(by_key) == {"4aa66046-1ca9-42f7-b409-6cc7dfce68a8", "q-scope", "q-judge"}
    assert repo.drafts[draft.id].status == "testing"
    assert repo.tests[run.id].status == "waiting"
    await svc.refresh(str(run.id))
    assert len(repo.questions) == 3
    assert len(await asks.operator_queue()) == 3
    # 执行许可不进入问题转派流程。
    assert {k: q.route for k, q in by_key.items()} == {
        "4aa66046-1ca9-42f7-b409-6cc7dfce68a8": None,
        "q-scope": "user",
        "q-judge": "user",
    }


def decline(run):
    return AuthorPermissionDecision(
        run_id=run.run_id,
        interaction_id="4aa66046-1ca9-42f7-b409-6cc7dfce68a8",
        approval_kind="codex",
        case_id="c1",
        target_state_version=6,
        subject_digest="a" * 64,
        decision="decline",
    )


async def test_platform_test_never_delegates_the_author_permission(testing) -> None:
    _, asks, repo, runtime, _, draft, run, by_key = testing
    local = str(by_key["4aa66046-1ca9-42f7-b409-6cc7dfce68a8"].id)
    req = str(draft.request_id)
    with pytest.raises(ConcurrencyConflictError):
        await asks.answer_as_operator(local, AnswerIn(text="yes"))
    with pytest.raises(NotFoundError):
        await asks.answer_as_user(OWNER, local, AnswerIn(text="yes"))
    with pytest.raises(NotFoundError):
        await asks.permission("operator", req, local, decline(run))
    [item] = await asks.trial_permissions(OWNER, req)
    assert item["question_id"] == local and item["run_id"] == run.run_id
    assert "subject" not in item
    prompt = await asks.permission(OWNER, req, local)
    assert prompt.subject["command"] == "python calc.py"
    assert prompt.choices == ("decline", "cancel")
    with pytest.raises(ConcurrencyConflictError):
        await asks.permission(
            OWNER,
            req,
            local,
            decline(run).model_copy(update={"run_id": "another-trial"}),
        )
    receipt = await asks.permission(OWNER, req, local, decline(run))
    assert receipt.decision == "decline" and not receipt.subject
    await repo.update_test(run.id, status="cancelled", report={"questions": []})
    [history] = await asks.trial_permissions(OWNER, req)
    assert not history["pending"] and history["question_id"] == local
    assert await asks.permission(OWNER, req, local) == receipt
    with pytest.raises(ConcurrencyConflictError):
        await asks.permission(OWNER, req, local, decline(run))
    assert not runtime.answers


async def test_the_author_approves_tools_in_his_own_test(testing) -> None:
    svc, asks, repo, runtime, _, _, _, by_key = testing
    platform = str(by_key["4aa66046-1ca9-42f7-b409-6cc7dfce68a8"].id)
    other = await accepted_request(svc)  # 另一个名称：平台测试还在跑那一个
    mine = await repo.create_draft(
        request_id=other.id,
        request_version=1,
        revision=1,
        version="1",
        manifest=manifest(),
        mode="self",
    )
    await repo.update_draft(mine.id, rules_reviewed_by="system:workdraft")
    test = await svc.start_self_test(
        OWNER,
        str(mine.id),
        environment_id=COMPUTER,
        workspace_root=COMPUTER_ROOT,
        budget_limit="5",
        timeout_seconds=600,
    )
    runtime.results[test.run_id] = waiting(test.run_id)
    await svc.refresh(str(test.id))
    approval = next(
        q
        for q in repo.questions.values()
        if q.run_id == test.run_id and q.kind == "tool_approval"
    )
    assert approval.route is None
    assert approval.id not in {q.id for q, _, _ in await asks.operator_queue()}
    with pytest.raises(NotFoundError):
        await asks.answer_as_operator(str(approval.id), AnswerIn(text="yes"))
    with pytest.raises(NotFoundError):
        await asks.permission(OWNER, str(other.id), platform)
    with pytest.raises(NotFoundError):
        await asks.permission(
            "someone-else", str(other.id), str(approval.id), decline(test)
        )
    done = await asks.permission(OWNER, str(other.id), str(approval.id), decline(test))
    assert done.decision == "decline" and done.run_id == test.run_id
    assert not runtime.answers


async def test_knowbench_judgements_go_to_the_user_only(testing) -> None:
    _, asks, _, runtime, _, _, _, by_key = testing
    judge = str(by_key["q-judge"].id)
    with pytest.raises(ConcurrencyConflictError) as raised:
        await asks.to_user(str(by_key["4aa66046-1ca9-42f7-b409-6cc7dfce68a8"].id))
    assert raised.value.code == "question_kind"
    with pytest.raises(ConcurrencyConflictError) as raised:
        await asks.to_user(judge)
    assert raised.value.code == "question_routed"  # 建出来就在用户那里
    with pytest.raises(ConcurrencyConflictError) as raised:
        await asks.answer_as_operator(judge, AnswerIn(text="按营业收入"))
    assert raised.value.code == "question_routed"
    assert {q.question_id for q, _, _ in await asks.user_queue(OWNER)} == {
        "q-scope",
        "q-judge",
    }
    assert await asks.user_queue("someone-else") == []
    with pytest.raises(NotFoundError):
        await asks.answer_as_user("someone-else", judge, AnswerIn(text="x"))
    done = await asks.answer_as_user(
        OWNER, judge, AnswerIn(text="按营业收入减营业成本")
    )
    assert done.answered_by == "user" and done.sent_at is not None
    assert runtime.answers[-1][1].answers[0].answered_by == "user"


async def test_user_answers_to_ask_before_are_remembered_for_retests(testing) -> None:
    svc, asks, repo, runtime, _, draft, run, by_key = testing
    scope = str(by_key["q-scope"].id)
    with pytest.raises(BadRequestError):
        await asks.answer_as_user(OWNER, scope, AnswerIn(option_id="9y"))
    await asks.answer_as_user(OWNER, scope, AnswerIn(option_id="3y"))
    request = repo.requests[draft.request_id]
    asked = case_question_digest({"input": {"question": "分析 2025 年报"}})
    assert request.case_answers == {
        "c1": {
            "question": asked,
            "answers": {"period": "3y"},
            "sources": {
                "period": ask_before_source(draft.manifest, "period", str(draft.id))
            },
        }
    }
    # 创意版本只插不改：答案另记，重测时并进用例，不再问
    assert not repo.versions[(request.id, 1)].cases[0]["input"].get("answers")
    runtime.results[run.run_id] = result(run.run_id, "error")
    await svc.refresh(str(run.id))
    await svc.start_test(str(draft.id), budget_limit="20", timeout_seconds=600)
    assert runtime.started[-1][1].cases[0].input.answers == {"period": "3y"}
    answered = await asks.answered_by_user(OWNER)
    assert await asks.answered_by_user("someone-else") == []
    assert [(q.question_id, q.answered_by) for q in answered] == [("q-scope", "user")]


async def test_we_answer_a_judgement_only_after_taking_it_with_a_reason(
    testing,
) -> None:
    _, asks, repo, runtime, _, draft, _, by_key = testing
    scope = str(by_key["q-scope"].id)
    for reason in ("", "   ", "长" * 201):
        with pytest.raises(BadRequestError) as bad:
            await asks.take(scope, reason)
        assert bad.value.code == "reason_required"
    with pytest.raises(ConcurrencyConflictError) as raised:
        await asks.take(str(by_key["4aa66046-1ca9-42f7-b409-6cc7dfce68a8"].id), "审批")
    assert raised.value.code == "question_kind"
    await asks.take(scope, "只是问取几年的数，按用例写的三年")
    taken = repo.questions[by_key["q-scope"].id]
    assert taken.route == "operator" and taken.route_reason.startswith("只是问")
    assert "q-scope" not in {q.question_id for q, _, _ in await asks.user_queue(OWNER)}
    with pytest.raises(ConcurrencyConflictError) as raised:
        await asks.take(scope, "再来一次")
    assert raised.value.code == "question_taken"
    done = await asks.answer_as_operator(scope, AnswerIn(option_id="3y"))
    assert done.answered_by == "operator"
    assert runtime.answers[-1][1].answers[0].answered_by == "operator"
    # 运营答的不算用户确认：不记，重测还会问
    assert repo.requests[draft.request_id].case_answers == {}


async def test_a_taken_question_can_go_back_to_the_user(testing) -> None:
    _, asks, repo, _, _, _, _, by_key = testing
    judge = str(by_key["q-judge"].id)
    await asks.take(judge, "以为是跑法问题")
    await asks.to_user(judge)
    back = repo.questions[by_key["q-judge"].id]
    assert back.route == "user" and back.route_reason is None
    with pytest.raises(ConcurrencyConflictError) as raised:
        await asks.answer_as_operator(judge, AnswerIn(text="x"))
    assert raised.value.code == "question_routed"


async def test_unsent_answers_are_resent_on_refresh(testing) -> None:
    svc, asks, repo, runtime, _, _, run, by_key = testing
    runtime.fail_answer = True
    kept = await asks.answer_as_user(
        OWNER, str(by_key["q-scope"].id), AnswerIn(option_id="3y")
    )
    assert (
        kept.sent_at is None and kept.last_error == "send failed: knowbench_unavailable"
    )
    assert kept.id in {q.id for q, _, _ in await asks.operator_queue()}
    runtime.fail_answer = False
    await svc.refresh(str(run.id))
    assert repo.questions[kept.id].sent_at is not None
    assert kept.id not in {q.id for q, _, _ in await asks.operator_queue()}
    assert runtime.answers[-1][1].answers[0].option_id == "3y"


async def test_questions_of_an_ended_test_are_gone_and_refused(testing) -> None:
    svc, asks, _, _, clock, _, run, by_key = testing
    # 等人回答的时间不计超时：超时 + 已等 + 最长等待 + 宽限之前都不算卡住
    clock.at += timedelta(seconds=600 + 600 + 6 * 60)
    with pytest.raises(ConcurrencyConflictError) as raised:
        await svc.reset_stuck(str(run.id))
    assert raised.value.code == "not_stuck"
    clock.at += timedelta(days=3)
    await svc.reset_stuck(str(run.id))
    with pytest.raises(ConcurrencyConflictError) as raised:
        await asks.answer_as_operator(
            str(by_key["4aa66046-1ca9-42f7-b409-6cc7dfce68a8"].id), AnswerIn(text="yes")
        )
    assert raised.value.code == "question_stale"
    assert await asks.operator_queue() == [] and await asks.user_queue(OWNER) == []


def test_the_contract_ties_waiting_to_questions() -> None:
    with pytest.raises(ValidationError):
        RunResultV1.model_validate(
            {"contract": CONTRACT, "run_id": "run-00001", "status": "waiting"}
        )
    with pytest.raises(ValidationError):
        result("run-00001", "running", questions=waiting("run-00001").questions)
    with pytest.raises(ValidationError):
        Answer(question_id="q", answered_by="user")
    with pytest.raises(ValidationError):
        Answer(question_id="q", decision="approve", text="x", answered_by="operator")
    Answer(question_id="q", option_id="other", text="自己写的", answered_by="user")


def test_remembered_answers_go_back_only_to_the_same_question() -> None:
    """改创意后编号换了位置、问题改了字：旧答案不当成用户确认过（Fable 评审 P1-6）。"""
    before = {"case_id": "c1", "input": {"question": "分析 2025 年报"}}
    from types import SimpleNamespace

    def edition(labels):
        ask = {
            "id": "period",
            "question": "选择年份范围",
            "options": [
                {"id": f"o{i}", "label": label} for i, label in enumerate(labels, 1)
            ],
        }
        return SimpleNamespace(
            id="edition",
            manifest={
                "pack": {
                    "method_units": [
                        {"contract": {"step_id": "s1", "ask_before": [ask]}}
                    ]
                }
            },
        )

    draft = edition(["三年", "五年"])
    answers = {
        "c1": {
            "question": case_question_digest(before),
            "answers": {"period": "3y"},
            "sources": {
                "period": ask_before_source(draft.manifest, "period", draft.id)
            },
        }
    }
    [same] = cases_for_test([before], answers, draft)
    assert same["input"]["answers"] == {"period": "3y"}
    [changed] = cases_for_test([before], answers, edition(["五年", "三年"]))
    assert "period" not in changed["input"]["answers"]
    moved = {"case_id": "c1", "input": {"question": "毛利率按哪个口径"}}
    [other] = cases_for_test([moved], answers, draft)
    assert "answers" not in other["input"]  # 这一问照样问用户
    written = {
        "case_id": "c1",
        "input": {"question": "分析 2025 年报", "answers": {"period": "5y"}},
    }
    [kept] = cases_for_test([written], answers, draft)
    assert kept["input"]["answers"] == {"period": "5y"}  # 用例自己写了的不覆盖


async def test_terminal_refresh_collects_late_charges_without_rewriting_evidence(
    testing,
):
    from app.domain.knowbots.test_run import RunResultV1

    svc, _, _, runtime, _, _, run, _ = testing

    def cancelled(spent):
        return RunResultV1(
            contract="knowbot-test-run/v1",
            run_id=run.run_id,
            status="cancelled",
            cost={"spent": spent},
        )

    runtime.results[run.run_id] = cancelled("1.00")
    first = await svc.refresh(str(run.id))
    runtime.results[run.run_id] = cancelled("1.25")
    second = await svc.refresh(str(run.id))
    assert second.report == first.report | {
        "cost": {"spent": "1.25", "currency": "CNY"}
    }
    runtime.results[run.run_id] = cancelled("1.00")
    assert (await svc.refresh(str(run.id))).report == second.report


async def test_closed_trial_cannot_reassign_pending_question(testing):
    svc, asks, repo, runtime, _, _, run, questions = testing
    runtime.results[run.run_id] = result(run.run_id, "error")
    await svc.refresh(str(run.id))
    q = questions["q-scope"]
    for operation in [asks.take(str(q.id), "only a test"), asks.to_user(str(q.id))]:
        with pytest.raises(ConcurrencyConflictError, match="no longer running"):
            await operation
    assert repo.questions[q.id].route == "user"


async def test_retest_uses_the_authors_extra_text_when_it_accompanies_a_choice(testing):
    svc, asks, _, runtime, _, draft, run, questions = testing
    await asks.answer_as_user(
        OWNER,
        str(questions["q-scope"].id),
        AnswerIn(option_id="3y", text="只取有完整披露的年份"),
    )
    answer = runtime.answers[-1][1].answers[0]
    assert (answer.option_id, answer.text) == ("3y", "只取有完整披露的年份")
    runtime.results[run.run_id] = result(run.run_id, "error")
    await svc.refresh(str(run.id))
    await svc.start_test(str(draft.id), budget_limit="20", timeout_seconds=600)
    assert runtime.started[-1][1].cases[0].input.answers == {"period": answer.text}


async def test_foreign_questions_are_filtered_before_loading_context(
    testing, monkeypatch
):
    from unittest.mock import AsyncMock

    _, asks, repo, *_ = testing
    lookup = AsyncMock(wraps=repo.find_test_by_run)
    monkeypatch.setattr(repo, "find_test_by_run", lookup)
    assert await asks.user_queue("no-requests") == []
    lookup.assert_not_awaited()
