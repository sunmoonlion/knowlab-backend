"""创意、受理、孵化、测试（SDD 0027、0037 第四节）。

专家的两道门与上架在 knowbot_experts。

没有退回：每个过程跑一次出一个结果，结果定了不改。

- 申请与修改（web端，用户）：申请出创意 v1，改一次出一个新版本；名称、运行方一生不变。
- 受理（管理端）：给某一版写受理单，查三样；不受理写理由，用户改创意出新版本再受理。
- 孵化（管理端，过渡做法：贴清单）：只能选受理了的版本；规则出处只认创意版本里的句子
  （补充方法 0035 取消，旧的留作历史、只读）。可以请用户审核：等用户答的不能测，用户说
  不行的不再测。
- 测试（管理端发起的平台测试，或作者自助）：都在作者的账号下、他的电脑上、用他的模型 key
  跑（decisions ⑯）；每次一个新编号；同一个名称同时只有一个在跑。平台出错
  （运行方报错、超时、开跑失败、运营判定卡住）结束这一次，准专家回到待测，再测是新
  编号。通过即出专家，版本号就是准专家的 x；x 已经出过专家的准专家不许再测（再孵化）。

发起测试先建测试、把准专家标成测试中并提交，再调运行方；运行方按 run_id 幂等，重试安全。
页面轮询时刷新，后台每分钟也刷一次在跑的（作者不开页面也更新，tasks/knowbot_refresh）。
刷新时，跑完了的用例各取一次产出——成稿与各步交回物（SDD 0037）：运营看来验证这一稿，用户
只看自己的。取不到的下次刷新再取；运行方说没有的记一句原因，不再取。
"""

from __future__ import annotations

import copy
import json
import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from app.application.errors.exceptions import (
    AppException,
    BadRequestError,
    ConcurrencyConflictError,
    NotFoundError,
    ServiceUnavailableError,
)
from app.application.ports.knowbots import (
    AcceptanceRecord,
    DeliveryRecord,
    DraftRecord,
    ExpertRecord,
    GrantRecord,
    KnowbaseDeliveryClient,
    KnowlabRepository,
    RequestRecord,
    RequestVersionRecord,
    RuntimeTestClient,
    TestOutputRecord,
    TestRecord,
)
from app.application.services.knowbot_grants import (
    live_incubation,
    process_live,
    require_process,
    reviewing,
    self_acceptance,
)
from app.domain.knowbots.delivery import basis as delivery_basis
from app.domain.knowbots.drafts import (
    CONSENT_VERSION,
    MANIFEST_SCHEMA,
    OUTPUTS_KEEP_DAYS,
    Idea,
    KnowbotRequestIn,
    ask_before_source,
    can_move,
    case_question_digest,
)
from app.domain.knowbots.lifecycle import (
    ACTIVE_TESTS,
    AcceptanceIn,
    RevisionIn,
    UserReviewIn,
    review_state,
    status_from_run,
)
from app.domain.knowbots.method_demand import FormalHandoff
from app.domain.knowbots.platform_grants import expiry as grant_expiry
from app.domain.knowbots.test_run import (
    CONTRACT,
    AnyRunRequest,
    RunCase,
    RunRequestV1,
    RunRequestV2,
    RunResultV1,
    first_route,
)

if TYPE_CHECKING:
    from app.application.services.knowbot_test_data import KnowbotTestData

log = logging.getLogger(__name__)

OWNER = re.compile(r"^[A-Za-z0-9._:@-]{1,512}$")
NO_OUTPUTS = "这次测试没有取产出：运行方没有这条用例的成稿与交回物"
OUTPUTS_PER_REFRESH = 10  # 一次刷新最多取几条用例的产出，其余下次刷新再取
STUCK_GRACE = timedelta(minutes=5)
# 测试运行授权的时限：测试的超时加最长等人，再留一小时；最长 14 天
GRANT_MARGIN_SECONDS = 3600
GRANT_MAX_SECONDS = 14 * 24 * 3600
# 一个问题最多等多久（所有者定 3 天）；过了运行方把那条用例记 needs_human
MAX_WAIT_SECONDS = 3 * 24 * 3600
MAX_VERSIONS = 200  # 一个创意最多改这么多版
REFRESH_BATCH = 200  # 后台一次最多刷新几个测试（多的下一次再刷）


def _conflict(message: str, code: str) -> ConcurrencyConflictError:
    return ConcurrencyConflictError(message, code=code)


def _require_testable_manifest(manifest: dict[str, Any]) -> None:
    if manifest.get("schema") == MANIFEST_SCHEMA:
        raise BadRequestError(
            "固定 v2 专家已退役，请在正式方法工作稿中孵化新版本",
            code="fixed_expert_retired",
        )


def _test_request(payload: dict[str, Any]) -> AnyRunRequest:
    """Reject incompatible author expectations before creating/charging a test."""
    try:
        manifest = payload.get("manifest", {})
        pack = manifest.get("pack", {})
        if pack.get("runtime_contract") == "knowbench/dynamic-methods/v3":
            return RunRequestV2.model_validate(
                {**payload, "contract": "knowbot-test-run/v2"}
            )
        return RunRequestV1.model_validate(payload)
    except ValidationError:
        raise BadRequestError(
            "The test request is invalid; check the final output names and case inputs",
            code="test_request_invalid",
        ) from None


async def require_model_key(
    runtimes: RuntimeTestClient, request: RequestRecord
) -> None:
    """作者在 knowbench 还没填模型 key：发起前就拦（SDD 0046 第三节「模型 key 用他在
    knowbench 填的，没填不能发起」）。测试与孵化一轮都在作者的账号下、用他的 key 跑
    （decisions ⑯），平台发起的也一样拦。运行方说不准（还没有这个接口）不拦，跑起来
    照旧会停。"""
    if await runtimes.model_key(request.runtime, request.owner_subject) is False:
        raise _conflict(
            "The author has no model key in knowbench yet", "model_key_missing"
        )


def parse_id(value: str | uuid.UUID, kind: str = "draft") -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(value)
    except (ValueError, TypeError) as exc:
        raise NotFoundError(f"No such {kind}", code=f"{kind}_not_found") from exc


def cases_for_test(
    cases: list[dict[str, Any]], answers: dict[str, Any], draft: DraftRecord
) -> list[dict[str, Any]]:
    """这一版的用例并上用户答过的开步前提问（用例自己写了的不覆盖）。

    答案记着当时那条用例问的是哪一句（摘要）：编号对上、问的也还是同一句才并，不然这一问
    照样问用户（Fable 评审 P1-6）。
    """
    merged = copy.deepcopy(cases)
    for case in merged:
        given = answers.get(str(case.get("case_id")))
        if not isinstance(given, dict) or given.get("question") != case_question_digest(
            case
        ):
            continue
        preset = case.setdefault("input", {}).setdefault("answers", {})
        for key, value in (given.get("answers") or {}).items():
            if (given.get("sources") or {}).get(key) == ask_before_source(
                draft.manifest, key, str(draft.id)
            ):
                preset.setdefault(key, value)
    return merged


STOP_PENDING = "rerun stop pending"
START_PENDING = "rerun start pending"


class KnowbotCreationService:
    def __init__(
        self,
        repo: KnowlabRepository,
        runtimes: RuntimeTestClient,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        on_refresh: Callable[[TestRecord, RequestRecord], Awaitable[None]]
        | None = None,
        test_data: KnowbotTestData | None = None,
        knowbase: KnowbaseDeliveryClient | None = None,
    ) -> None:
        self.repo = repo
        self.runtimes = runtimes
        self.now = now
        self.on_refresh = on_refresh
        # 配了 knowbase：测试集与测试里专家提出的数据（SDD 0046 第三节）
        self.test_data = test_data
        # 配了 knowbase：测试证据进产出区、平台重跑的机器授权（0043 第 2.6、2.7 节）
        self.knowbase = knowbase

    # ---------- 用户：申请与修改 ----------
    async def _validate_method_choices(self, owner: str, idea: Idea) -> None:
        # Reuse the method owner's immutable version/integrity checks. Local import
        # avoids the existing methods -> creation-service helper dependency.
        from app.application.services.knowbot_methods import KnowbotMethodService

        methods = KnowbotMethodService(self.repo)
        for choice in (*(idea.method_choices or ()), *(idea.template_sources or ())):
            record = await methods.get(owner, str(choice.method_id), choice.version)
            if record.digest != choice.digest:
                raise ConcurrencyConflictError(
                    "Chosen method digest differs; reload the exact version",
                    code="method_integrity",
                )

    async def submit(self, owner_subject: str, body: KnowbotRequestIn) -> RequestRecord:
        """申请：出创意 v1。"""
        if not OWNER.fullmatch(owner_subject or ""):
            raise BadRequestError("The owner is invalid", code="owner_invalid")
        if body.runtime not in self.runtimes.registered():
            raise BadRequestError(
                "This runtime is not registered", code="runtime_not_registered"
            )
        async with self.repo.transaction():
            await self._validate_method_choices(owner_subject, body.idea)
            created = await self.repo.create_request(
                owner_subject=owner_subject,
                title=body.title,
                runtime=body.runtime,
                idea=body.idea.model_dump(mode="json", exclude_none=True),
                cases=[c.model_dump(mode="json") for c in body.cases],
                consent_version=CONSENT_VERSION,
            )
            # 选了模式（SDD 0046 第四节）：自助的记「自助（不受理）」直接进工作稿；
            # 请平台的同时记一张孵化授权，等运营正式受理
            if body.mode == "self":
                await self.repo.add_acceptance(
                    self_acceptance(created.id, 1, self.now())
                )
            else:
                assert body.budget_limit is not None
                await self.repo.add_grant(
                    GrantRecord(
                        id=uuid.uuid4(),
                        request_id=created.id,
                        kind="incubate",
                        status="pending",
                        budget_limit=body.budget_limit,
                        granted_by=owner_subject,
                        granted_at=self.now(),
                    )
                )
                await self.repo.set_incubation_mode(created.id, "platform")
            found = await self.repo.get_request(created.id)
            assert found is not None
            return found

    async def submit_from_runtime(
        self,
        owner_subject: str,
        body: FormalHandoff,
        *,
        runtime: str,
    ) -> tuple[RequestRecord, bool]:
        """Record the approved gap and open the owner’s studio draft atomically."""
        if not OWNER.fullmatch(owner_subject or ""):
            raise BadRequestError("The owner is invalid", code="owner_invalid")
        question = (body.question or "").strip()
        if not question:
            raise BadRequestError("The question is empty", code="question_empty")

        def existing(mine: RequestRecord) -> tuple[RequestRecord, bool]:
            if (mine.origin or {}).get("request_digest") != body.digest():
                raise ConcurrencyConflictError(
                    "The incubation request changed under the same key",
                    code="incubation_request_conflict",
                )
            return mine, False

        async def replay():
            mine = await self.repo.request_by_origin(owner_subject, body.key)
            if mine is None:
                return None
            if not await self.repo.get_request(mine.id):
                raise ConcurrencyConflictError(
                    "This handoff has retired", code="incubation_request_retired"
                )
            return existing(mine)

        if previous := await replay():
            return previous
        title = question.splitlines()[0].strip()[:80] or question[:80]
        try:
            async with self.repo.transaction():
                source = None
                mode = "new"
                if body.reference:
                    source = await self.repo.method_version(
                        body.reference.method_id, body.reference.version
                    )
                    if source is None or source.digest != body.reference.digest:
                        raise BadRequestError(
                            "Source method version changed", code="method_integrity"
                        )
                    if (
                        source.owner_subject != owner_subject
                        and source.provenance.get("visibility") != "public"
                    ):
                        raise BadRequestError(
                            "This version cannot accept external feedback",
                            code="method_integrity",
                        )
                    mode = (
                        "author_revision"
                        if source.owner_subject == owner_subject
                        else "user_demand"
                    )
                studio_mid = source.method_id if source else uuid.uuid4()
                handoff = {
                    **(
                        {"studio_method_id": str(studio_mid)}
                        if mode != "user_demand"
                        else {}
                    ),
                    "handoff": mode,
                    "handoff_contract": body.contract,
                    **(
                        {"suggested_plan": body.suggested_plan.model_dump(mode="json")}
                        if body.suggested_plan
                        else {}
                    ),
                    **(
                        {"htn_tree": body.htn_tree} if body.htn_tree is not None else {}
                    ),
                    **(
                        {"draft_contract": body.draft_contract}
                        if body.draft_contract is not None
                        else {}
                    ),
                    **(
                        {
                            "next_version": await self.repo.method_head(
                                source.method_id
                            )
                            + 1
                        }
                        if source and mode == "author_revision"
                        else {}
                    ),
                    "request_digest": body.digest(),
                    "gap": body.gap,
                    "method_reference": body.reference.model_dump(mode="json")
                    if body.reference
                    else None,
                }
                created = await self.repo.create_request(
                    owner_subject=owner_subject,
                    title=title,
                    runtime=runtime,
                    idea={"kind": "question", "question": question},
                    cases=[],
                    consent_version=0,
                    origin={
                        "app": runtime,
                        "project_id": body.project_id,
                        "task_id": body.task_id,
                        "key": body.key,
                        **handoff,
                    },
                )
                if mode != "user_demand":
                    from app.application.services.method_drafts import (
                        HandoffSeedIn,
                        MethodDraftService,
                    )
                    from app.domain.knowbots.formal_method import MethodDraftV2
                    from app.domain.knowbots.formal_method_admission import (
                        FormalMethodSource,
                    )

                    contract = body.draft_contract
                    provenance = source.provenance if source else {}
                    if source:
                        contract = provenance.get("studio_draft")
                        if contract is None:
                            raise BadRequestError(
                                "This version has no studio draft",
                                code="method_draft_not_found",
                            )
                        try:
                            restored = MethodDraftV2.model_validate(contract)
                            if restored.to_definition().digest() != source.digest:
                                raise ValueError("Mismatched studio snapshot")
                        except ValueError as exc:
                            raise BadRequestError(
                                "Invalid frozen studio snapshot",
                                code="method_integrity",
                            ) from exc
                    seed = HandoffSeedIn(
                        title=title,
                        goal=body.gap,
                        draft_contract=MethodDraftV2.model_validate(contract)
                        if contract is not None
                        else None,
                        htn_state={"tree": body.htn_tree}
                        if body.htn_tree is not None
                        else None,
                        origin=handoff,
                    )
                    await MethodDraftService(self.repo).create_from_handoff(
                        owner_subject,
                        seed,
                        method_id=studio_mid,
                        request_id=created.id,
                        source=FormalMethodSource.model_validate(provenance["source"])
                        if provenance.get("source")
                        else None,
                        allowed_callers=tuple(
                            provenance.get("allowed_callers", ("host",))
                        ),
                    )
                await self.repo.add_acceptance(
                    self_acceptance(created.id, 1, self.now())
                )
        except Exception:
            if previous := await replay():
                return previous
            raise
        found = await self.repo.get_request(created.id)
        assert found is not None
        return found, True

    async def default_mode(self, owner_subject: str) -> str:
        """新申请默认的模式：他上次选的。

        第一次没有默认，让他自己选（SDD 0046 第四节）。
        """
        mine = await self.repo.list_requests_for_owner(owner_subject)
        latest = max(mine, key=lambda r: r.created_at or self.now(), default=None)
        if latest is None:
            return ""
        grants = await self.repo.list_grants([latest.id])
        previous = next((g for g in reversed(grants) if g.kind == "incubate"), None)
        if previous is None or (
            previous.status == "revoked" and previous.ended_by == owner_subject
        ):
            return "self"
        return "platform"

    async def revise(
        self, owner_subject: str, request_id: str, body: RevisionIn
    ) -> RequestVersionRecord:
        """改创意：出一个新版本，旧版本不变；正在跑的测试不受影响。"""
        request = await self.my_request(owner_subject, request_id)
        async with self.repo.transaction():
            await self.repo.lock_request(request.id)
            current = await self.repo.get_request(request.id)
            assert current is not None
            if current.latest_version >= MAX_VERSIONS:
                raise _conflict(f"At most {MAX_VERSIONS} versions", "too_many_versions")
            await self._validate_method_choices(owner_subject, body.idea)
            added = await self.repo.add_version(
                request_id=request.id,
                version=current.latest_version + 1,
                idea=body.idea.model_dump(mode="json", exclude_none=True),
                cases=[c.model_dump(mode="json") for c in body.cases],
                consent_version=CONSENT_VERSION,
                created_by=owner_subject,
            )
            # 自助的新版本照样「自助（不受理）」；平台的新版本等运营正式受理
            if current.incubation_mode == "self":
                await self.repo.add_acceptance(
                    self_acceptance(request.id, added.version, self.now())
                )
            return added

    async def consent(self, owner_subject: str, request_id: str) -> None:
        """用户同意新一版测试数据说明（SDD 0037）：之后的测试才取、才显示产出。"""
        request = await self.my_request(owner_subject, request_id)
        if request.consent_version >= CONSENT_VERSION:
            return
        async with self.repo.transaction():
            await self.repo.set_consent_version(request.id, CONSENT_VERSION)

    async def my_request(self, owner_subject: str, request_id: str) -> RequestRecord:
        """自己的一个创意。不是自己的与没有的一样，都是 404。"""
        request = await self.repo.get_request(parse_id(request_id, "request"))
        if request is None or request.owner_subject != owner_subject:
            raise NotFoundError("No such request", code="request_not_found")
        return request

    async def my_draft(
        self, owner_subject: str, draft_id: str
    ) -> tuple[DraftRecord, RequestRecord]:
        """自己的一位准专家。不是自己的与没有的一样，都是 404。"""
        draft = await self.repo.get_draft(parse_id(draft_id))
        request = (
            None if draft is None else await self.repo.get_request(draft.request_id)
        )
        if (
            draft is None
            or draft.manifest.get("schema") == MANIFEST_SCHEMA
            or request is None
            or request.owner_subject != owner_subject
        ):
            raise NotFoundError("No such draft", code="draft_not_found")
        return draft, request

    async def my_test(
        self, owner_subject: str, test_id: str
    ) -> tuple[TestRecord, RequestRecord]:
        """自己的一次测试。不是自己的与没有的一样，都是 404。"""
        test, request = await self.test_with_request(test_id)
        if request.owner_subject != owner_subject:
            raise NotFoundError("No such test", code="test_not_found")
        return test, request

    async def test_outputs(
        self, test: TestRecord, request: RequestRecord
    ) -> Sequence[TestOutputRecord] | None:
        """这次测试取到的产出（SDD 0037）。创意没同意新说明的回 None（不显示）。"""
        if request.consent_version < CONSENT_VERSION:
            return None
        return await self.repo.list_test_outputs(test.draft_id, test.run_id)

    async def my_test_execution(
        self, owner_subject: str, test_id: str, case_id: str | None
    ) -> dict[str, Any]:
        test, request = await self.my_test(owner_subject, test_id)
        if request.consent_version < CONSENT_VERSION:
            raise BadRequestError(
                "Accept the test evidence notice first", code="test_consent_required"
            )
        return await self.runtimes.execution(
            request.runtime, test.run_id, request.owner_subject, case_id
        )

    # ---------- 管理端：查 ----------
    async def request_detail(self, request_id: str) -> RequestRecord:
        request = await self.repo.get_request(parse_id(request_id, "request"))
        if request is None:
            raise NotFoundError("No such request", code="request_not_found")
        return request

    async def draft(self, draft_id: str) -> DraftRecord:
        found = await self.repo.get_draft(parse_id(draft_id))
        if found is None or found.manifest.get("schema") == MANIFEST_SCHEMA:
            raise NotFoundError("No such draft", code="draft_not_found")
        return found

    async def test_with_request(self, test_id: str) -> tuple[TestRecord, RequestRecord]:
        test = await self.repo.get_test(parse_id(test_id, "test"))
        if test is None:
            raise NotFoundError("No such test", code="test_not_found")
        draft = await self.repo.get_draft(test.draft_id)
        if draft is None or draft.manifest.get("schema") == MANIFEST_SCHEMA:
            raise NotFoundError("No such test", code="test_not_found")
        request = await self.repo.get_request(test.request_id)
        assert request is not None
        return test, request

    async def operator_draft(self, draft_id: str) -> DraftRecord:
        """管理端按编号取准专家：运营只看得到作者授权给平台的（SDD 0046 第四节）——
        孵化授权还有效时的平台准专家，或作者交平台测的那一位；其余与没有的一样，
        都是 404。"""
        found = await self.draft(draft_id)
        if not await self._shown_to_operator(found):
            raise NotFoundError("No such draft", code="draft_not_found")
        return found

    async def operator_test(self, test_id: str) -> tuple[TestRecord, RequestRecord]:
        """管理端按编号取测试：平台测的、测的是运营看得到的准专家；其余与没有的一样，
        都是 404（SDD 0046 第四节）。"""
        test, request = await self.test_with_request(test_id)
        draft = await self.repo.get_draft(test.draft_id)
        if (
            test.mode not in ("platform", "rerun")
            or draft is None
            or not await self._shown_to_operator(draft)
        ):
            raise NotFoundError("No such test", code="test_not_found")
        return test, request

    async def _shown_to_operator(self, draft: DraftRecord) -> bool:
        grants = await self.repo.list_grants([draft.request_id])
        now = self.now()
        if draft.mode == "platform" and live_incubation(grants, now):
            return True
        if any(
            g.kind == "test"
            and g.draft_id == draft.id
            and g.status in ("pending", "active")
            and (g.expires_at is None or g.expires_at > now)
            for g in grants
        ):
            return True
        # 作者交审了这一版、授权还在（在审、没撤）：审完运营就看不到清单与测试了
        # （SDD 0046 第五节「审完撤销」）
        experts = {
            e.id
            for e in await self.repo.list_experts([draft.request_id])
            if e.draft_id == draft.id
        }
        request = await self.repo.get_request(draft.request_id)
        if request:
            for delivery in await self.repo.list_deliveries([draft.request_id]):
                if delivery.expert_id in experts and await process_live(
                    self.knowbase, delivery, request.owner_subject, "review"
                ):
                    return True
        return False

    async def _test_grant(self, draft: DraftRecord) -> GrantRecord:
        """Only an active grant for this exact draft can fund a platform test."""
        request = await self.repo.get_request(draft.request_id)
        grants = await self.repo.list_grants([draft.request_id])
        now = self.now()
        matches = [
            g
            for g in grants
            if request
            and g.granted_by == request.owner_subject
            and g.kind == "test"
            and g.draft_id == draft.id
            and g.status == "active"
            and g.ended_at is None
            and g.expires_at is not None
            and g.expires_at > now
        ]
        if len(matches) != 1:
            raise _conflict("Test authorization required", "not_authorised")
        return matches[0]

    async def platform_budget(self, draft: DraftRecord) -> str:
        grant = await self._test_grant(draft)
        return f"{grant.budget_limit:.2f}"

    # ---------- 管理端：受理 ----------
    async def accept(
        self, request_id: str, version: int, body: AcceptanceIn, decider: str
    ) -> AcceptanceRecord:
        """给创意的某一版写正式受理单。一个版本一张，写了不改。

        只受理作者请了平台孵化的（还有效的孵化授权）：受理了授权生效（30 天），不受理
        授权结束、名称转回自助（SDD 0046 第四节，decisions 10-29）。这一版原来是
        「自助（不受理）」的（作者后来转了平台），换成这张正式的。

        先锁这个名称：两个运营同时写同一版，后到的回 409 而不是撞主键（Kimi 评审
        第 6 条）。
        """
        rid = parse_id(request_id, "request")
        async with self.repo.transaction():
            await self.repo.lock_request(rid)
            if await self.repo.get_version(rid, version) is None:
                raise NotFoundError("No such version", code="version_not_found")
            now = self.now()
            grant = live_incubation(list(await self.repo.list_grants([rid])), now)
            if grant is None:
                raise NotFoundError("No such request", code="request_not_found")
            existing = await self.repo.get_acceptance(rid, version)
            if existing is not None and existing.kind != "self":
                raise _conflict(
                    "This version already has its acceptance", "already_decided"
                )
            record = AcceptanceRecord(
                request_id=rid,
                version=version,
                accepted=body.accepted,
                checks={k: v.model_dump(mode="json") for k, v in body.checks.items()},
                reason=body.reason.strip() or None,
                decided_by=decider,
                decided_at=now,
            )
            if existing is None:
                await self.repo.add_acceptance(record)
            else:
                await self.repo.replace_acceptance(record)
            request = await self.repo.get_request(rid)
            if request and request.latest_version == version:
                if body.accepted and grant.status == "pending":
                    await self.repo.update_grant(
                        grant.id,
                        status="active",
                        decided_by=decider,
                        decided_at=now,
                        expires_at=grant_expiry(now),
                    )
                elif not body.accepted:
                    await self.repo.update_grant(
                        grant.id,
                        status="declined",
                        decided_by=decider,
                        decided_at=now,
                        ended_at=now,
                        reason=record.reason,
                    )
                    await self.repo.set_incubation_mode(rid, "self")
            return record

    async def _locked(self, draft_id: str | uuid.UUID) -> DraftRecord:
        draft = await self.repo.get_draft(parse_id(draft_id), for_update=True)
        if draft is None:
            raise NotFoundError("No such draft", code="draft_not_found")
        return draft

    async def _move(self, draft: DraftRecord, target: str, **changes: Any) -> None:
        if not can_move(draft.status, target):
            raise _conflict(
                f"A {draft.status} draft cannot become {target}", "draft_state"
            )
        await self.repo.update_draft(draft.id, status=target, **changes)

    async def request_user_review(self, draft_id: str, requester: str) -> None:
        """请用户审核这位准专家（web端「审核」里一条待办）。只在待测、还没请过时。"""
        async with self.repo.transaction():
            draft = await self._locked(draft_id)
            if draft.manifest.get("schema") == MANIFEST_SCHEMA:
                raise NotFoundError("No such draft", code="draft_not_found")
            if draft.status != "pending_test":
                raise _conflict("Only a pending draft is reviewed", "draft_state")
            if draft.user_review:
                raise _conflict("The user was already asked", "review_requested")
            await self.repo.update_draft(
                draft.id,
                user_review={
                    "requested_by": requester,
                    "requested_at": self.now().isoformat(),
                },
            )

    async def answer_user_review(
        self, owner_subject: str, draft_id: str, body: UserReviewIn
    ) -> DraftRecord:
        """用户审核准专家：行 / 不行（不行要说哪里不对，不再测，等再孵化）。"""
        draft, _ = await self.my_draft(owner_subject, draft_id)
        async with self.repo.transaction():
            current = await self._locked(draft.id)
            if review_state(current.user_review) != "pending":
                raise _conflict("Nothing to review", "review_not_pending")
            await self.repo.update_draft(
                current.id,
                user_review={
                    **(current.user_review or {}),
                    "ok": body.ok,
                    "note": body.note.strip(),
                    "answered_at": self.now().isoformat(),
                },
            )
        found = await self.repo.get_draft(draft.id)
        assert found is not None
        return found

    async def review_rules(self, draft_id: str, reviewer: str) -> None:
        """发起测试前逐条核过规则出处（C-L1）。只在待测时做。"""
        async with self.repo.transaction():
            draft = await self._locked(draft_id)
            if draft.manifest.get("schema") == MANIFEST_SCHEMA:
                raise NotFoundError("No such draft", code="draft_not_found")
            if draft.status != "pending_test":
                raise _conflict("Only a pending draft is reviewed", "draft_state")
            await self.repo.update_draft(
                draft.id, rules_reviewed_by=reviewer, rules_reviewed_at=self.now()
            )

    # ---------- 管理端：测试 ----------
    async def start_test(
        self,
        draft_id: str,
        *,
        timeout_seconds: int,
        budget_limit: str | None = None,
        starter: str | None = None,
        runner: dict[str, str] | None = None,
        recheck_assignment: Callable[[], Awaitable[None]] | None = None,
    ) -> TestRecord:
        """拿一位准专家按用例跑一次：新编号。都在作者的账号下跑（decisions ⑯）：runner
        给了就是作者自助，在他选的电脑上（{environment_id, workspace_root}，SDD 0046
        第三节）；没给是运营发起的平台测试，用作者上次自助测试用过的电脑与目录，测试仍记
        平台模式（谁发起、谁看结果不变）。

        费用上限：自助的是作者这次填的；平台的是作者在授权里设的（`platform_budget`）。"""
        mode = "self" if runner else "platform"
        grant = None
        if runner is None:
            op_draft = await self.operator_draft(draft_id)
            grant = await self._test_grant(op_draft)
            budget_limit = f"{grant.budget_limit:.2f}"
            await self._key_ready(draft_id)
            runner = await self._authors_computer(draft_id)
        else:
            await self._key_ready(draft_id)
        assert budget_limit is not None
        async with self.repo.transaction():
            # The hook obtains external evidence first and locks the same
            # application before comparing the selected claim.
            if grant is not None and recheck_assignment:
                await recheck_assignment()
            found = await self.repo.get_draft(parse_id(draft_id))
            if found is None:
                raise NotFoundError("No such draft", code="draft_not_found")
            await self.repo.lock_request(found.request_id)
            draft = await self._locked(found.id)
            if grant is not None:
                current = await self.repo.get_grant(grant.id, for_update=True)
                if current != grant or await self._test_grant(draft) != grant:
                    raise _conflict("Test authorization changed", "not_authorised")
            if draft.status != "pending_test":
                raise _conflict("Only a pending draft is tested", "draft_state")
            if any(
                e.draft_id == draft.id
                for e in await self.repo.list_experts([draft.request_id])
            ):
                raise _conflict(
                    "This draft has been released; create a new draft to test",
                    "draft_state",
                )
            if not draft.rules_reviewed_by:
                raise _conflict(
                    "Review every rule source before testing", "rules_not_reviewed"
                )
            state = review_state(draft.user_review)
            if state == "pending":
                raise _conflict("The user has not reviewed it yet", "review_pending")
            if state == "not_ok":
                raise _conflict(
                    "The user said this draft is not right; incubate again",
                    "review_rejected",
                )
            experts = await self.repo.list_experts([draft.request_id])
            if any(str(e.version) == draft.version for e in experts):
                raise _conflict(
                    "This draft aims at a version that is already an expert; "
                    "incubate again",
                    "version_taken",
                )
            tests = await self.repo.list_tests(request_ids=[draft.request_id])
            if any(t.status in ACTIVE_TESTS for t in tests):
                raise _conflict(
                    "Another test of this knowbot is running", "test_running"
                )
            request = await self.repo.get_request(draft.request_id)
            version = await self.repo.get_version(
                draft.request_id, draft.request_version
            )
            assert request is not None and version is not None
            if not version.cases:
                # 从 knowbench 转来的问题申请先不带用例（第 4.9 节第 6 条）
                raise _conflict(
                    "This idea version has no test cases; add them and publish again",
                    "cases_missing",
                )
            test_id = uuid.uuid4()
            run = _test_request(
                {
                    "contract": CONTRACT,
                    "run_id": f"knowlab-test-{test_id}",
                    "owner_subject": request.owner_subject,
                    "manifest": draft.manifest,
                    "cases": cases_for_test(version.cases, request.case_answers, draft),
                    "budget": {"limit": budget_limit},
                    "timeout_seconds": timeout_seconds,
                    "max_wait_seconds": MAX_WAIT_SECONDS,
                    "runner": {"kind": "user", **runner},
                }
            )
            test = await self.repo.create_test(
                TestRecord(
                    id=test_id,
                    request_id=draft.request_id,
                    number=max((t.number for t in tests), default=0) + 1,
                    draft_id=draft.id,
                    status="queued",
                    run_id=run.run_id,
                    started_at=self.now(),
                    budget_limit=budget_limit,
                    timeout_seconds=timeout_seconds,
                    started_by=starter,
                    mode=mode,
                    environment_id=runner["environment_id"],
                    workspace_root=runner["workspace_root"],
                )
            )
            await self._move(draft, "testing")
        grants: list[str] = []
        if self.test_data is not None:
            # 带测试集发起：有的用例每条签一张授权、带上钉住的几份（不跑第 0 步）
            try:
                cases, set_version, grants = await self.test_data.with_test_set(
                    request,
                    [c.model_dump(mode="json") for c in run.cases],
                    run_id=run.run_id,
                    ttl_seconds=min(
                        GRANT_MAX_SECONDS,
                        timeout_seconds + MAX_WAIT_SECONDS + GRANT_MARGIN_SECONDS,
                    ),
                )
            except AppException as exc:
                await self._end_on_platform(test.id, f"test grant refused: {exc.code}")
                raise
            if set_version is not None:
                run = run.model_copy(
                    update={"cases": tuple(RunCase.model_validate(c) for c in cases)}
                )
                async with self.repo.transaction():
                    await self.repo.update_test(
                        test.id, test_set_version=set_version, case_grants=grants
                    )
        try:
            result = await self.runtimes.start(request.runtime, run)
        except AppException as exc:
            await self._end_on_platform(test.id, f"start failed: {exc.code}")
            if self.test_data is not None:
                await self.test_data.revoke(grants)
            raise
        if result.final:
            await self._finish(test.id, result)
        else:
            await self._progress(test.id, result)
        started = await self.repo.get_test(test.id)
        assert started is not None
        return started

    async def start_self_test(
        self,
        owner_subject: str,
        draft_id: str,
        *,
        environment_id: str,
        workspace_root: str,
        budget_limit: str,
        timeout_seconds: int,
    ) -> TestRecord:
        """自助测试（SDD 0046 第三节）：用户本人在他自己的电脑上、用他的模型 key 跑，
        费用上限他自己设。只有自己的准专家。"""
        await self.my_draft(owner_subject, draft_id)
        return await self.start_test(
            draft_id,
            budget_limit=budget_limit,
            timeout_seconds=timeout_seconds,
            starter=owner_subject,
            runner={"environment_id": environment_id, "workspace_root": workspace_root},
        )

    async def _key_ready(self, draft_id: str) -> None:
        found = await self.repo.get_draft(parse_id(draft_id))
        request = (
            None if found is None else await self.repo.get_request(found.request_id)
        )
        if found is None or request is None:
            raise NotFoundError("No such draft", code="draft_not_found")
        _require_testable_manifest(found.manifest)
        await require_model_key(self.runtimes, request)

    async def _authors_computer(self, draft_id: str) -> dict[str, str]:
        """平台测试在哪跑（decisions ⑯）：作者上次自助测试用过的电脑与目录，先向运行方
        列他的电脑，确认那台还在、目录还在白名单里（不要求此刻在线：不在线的测试停在
        「等电脑」）。作者从没接入过电脑、或那台不在了，不能发起。"""
        found = await self.repo.get_draft(parse_id(draft_id))
        request = (
            None if found is None else await self.repo.get_request(found.request_id)
        )
        if found is None or request is None:
            raise NotFoundError("No such draft", code="draft_not_found")
        last = await self.repo.last_self_test(request.owner_subject)
        if last is not None:
            computers = await self.runtimes.computers(
                request.runtime, request.owner_subject
            )
            there = next(
                (
                    c
                    for c in computers
                    if c.get("environment_id") == last.environment_id
                ),
                None,
            )
            if there is not None and last.workspace_root in list(
                there.get("roots") or []
            ):
                assert last.environment_id is not None
                assert last.workspace_root is not None
                return {
                    "environment_id": last.environment_id,
                    "workspace_root": last.workspace_root,
                }
        raise _conflict(
            "The author has no usable computer yet: platform tests run on the "
            "computer and folder of the author's last own test",
            "author_has_no_computer",
        )

    async def my_computers(self, owner_subject: str, draft_id: str) -> dict[str, Any]:
        """选电脑（SDD 0046 第三节）：他接入过的电脑，与上次自助测试用的那台
        与根目录。"""
        _, request = await self.my_draft(owner_subject, draft_id)
        found = await self.runtimes.computers(request.runtime, owner_subject)
        last = await self.repo.last_self_test(owner_subject)
        return {
            "computers": found,
            "last": {
                "environment_id": last.environment_id,
                "workspace_root": last.workspace_root,
            }
            if last
            else None,
            # 模型 key 填了没有：没填页面先拦（SDD 0046 第三节），None 是说不准
            "model_key": await self.runtimes.model_key(request.runtime, owner_subject),
        }

    async def stop_mine(self, owner_subject: str, test_id: str) -> TestRecord:
        """Stop via the runtime; do not fabricate a local terminal state."""
        test, request = await self.my_test(owner_subject, test_id)
        if test.status not in ACTIVE_TESTS:
            return test
        result = await self.runtimes.cancel(request.runtime, test.run_id)
        if result.run_id != test.run_id or not result.final:
            raise _conflict(
                "The runtime has not confirmed stopping this run",
                "test_stop_unconfirmed",
            )
        await self._finish(test.id, result)
        await self._collect_outputs(test, request, result)
        found = await self.repo.get_test(test.id)
        assert found is not None
        return found

    async def refresh_mine(self, owner_subject: str, test_id: str) -> TestRecord:
        """自己的测试刷新一次（自助测试的页面轮询）。"""
        test, request = await self.test_with_request(test_id)
        if request.owner_subject != owner_subject:
            raise NotFoundError("No such test", code="test_not_found")
        return await self.refresh(str(test.id))

    async def refresh(self, test_id: str) -> TestRecord:
        """问运行方结果；有了结论就记下（通过的出专家）。测完了还缺的产出补取。"""
        test, request = await self.test_with_request(test_id)
        if test.status in ACTIVE_TESTS:
            if test.mode == "rerun":
                # 重跑输入已经冻结，撤权或结果未明时不补送问题和资料。
                if test.error not in (STOP_PENDING, START_PENDING) and self.on_refresh:
                    await self.on_refresh(test, request)
                result = await self.runtimes.status(request.runtime, test.run_id)
                if result.run_id != test.run_id:
                    raise _conflict("The runtime answered another run", "run_mismatch")
                if result.final:
                    await self._finish(test.id, result)
                elif test.error != STOP_PENDING:
                    await self._progress(test.id, result)
                updated = await self.repo.get_test(test.id)
                assert updated is not None
                return updated
            if self.on_refresh is not None:
                await self.on_refresh(test, request)  # 先补送答过但没送到的答案
            if self.test_data is not None:
                await self.test_data.advance(test, request)  # 在取的数据办完了没有
            result = await self.runtimes.status(request.runtime, test.run_id)
            if result.run_id != test.run_id:
                raise _conflict("The runtime answered another run", "run_mismatch")
            if result.final:
                await self._finish(test.id, result)
            else:
                await self._progress(test.id, result)
            await self._collect_outputs(test, request, result)
        elif test.report:
            previous = RunResultV1.model_validate(test.report)
            try:
                latest = await self.runtimes.status(request.runtime, test.run_id)
            except AppException as exc:
                if exc.status_code not in (404, 410, 502, 503, 504):
                    raise
            else:
                if latest.run_id != test.run_id:
                    raise _conflict("The runtime answered another run", "run_mismatch")
                if latest.cost:
                    async with self.repo.transaction():
                        current = await self.repo.get_test(test.id, for_update=True)
                        if (
                            current
                            and current.run_id == latest.run_id
                            and current.report
                        ):
                            stored = RunResultV1.model_validate(current.report)
                            if stored.cost is None or Decimal(
                                latest.cost.spent
                            ) > Decimal(stored.cost.spent):
                                await self.repo.update_test(
                                    test.id,
                                    report=current.report
                                    | {"cost": latest.cost.model_dump(mode="json")},
                                )
            await self._collect_outputs(test, request, previous)
        found = await self.repo.get_test(test.id)
        assert found is not None
        return found

    async def refresh_active(self) -> int:
        """后台定时刷新（作者不开页面也更新）：在跑的测试每个刷新一次，同页面轮询
        （refresh）。一个出错记一条日志，不挡别的。回刷新了几个。"""
        done = 0
        async with self.repo.transaction():
            tests = await self.repo.next_tests_to_refresh(
                ACTIVE_TESTS, REFRESH_BATCH, self.now()
            )
        for test in tests:
            try:
                await self.refresh(str(test.id))
            except AppException as exc:
                log.warning(
                    "knowbot test not refreshed test=%s code=%s", test.id, exc.code
                )
                continue
            done += 1
        return done

    async def _collect_outputs(
        self, test: TestRecord, request: RequestRecord, result: RunResultV1
    ) -> None:
        """有结论的用例各取一次产出（SDD 0037），一次刷新最多取 OUTPUTS_PER_REFRESH 条。

        只为同意了新说明的创意取。运行方不可达、还是旧版：这一轮就停，下次刷新再
        取；回包不合契约、答错用例：确定的错，记下原因不再取；运行方说没有：记一句
        原因（审读 10-19）。
        """
        if result.run_id != test.run_id:
            return
        if request.consent_version < CONSENT_VERSION:
            return
        have = await self.repo.test_output_cases(test.draft_id, test.run_id)
        todo = [c.case_id for c in result.cases if c.case_id not in have]
        for case_id in todo[:OUTPUTS_PER_REFRESH]:
            note = None
            try:
                found = await self.runtimes.outputs(
                    request.runtime, test.run_id, case_id
                )
            except ServiceUnavailableError as exc:
                log.warning(
                    "knowbot test outputs not fetched test=%s case=%s code=%s",
                    test.id,
                    case_id,
                    exc.code,
                )
                return
            except AppException as exc:
                found, note = None, f"运行方回的产出不合约定（{exc.code}），没有存"
            async with self.repo.transaction():
                await self.repo.put_test_output(
                    TestOutputRecord(
                        draft_id=test.draft_id,
                        run_id=test.run_id,
                        case_id=case_id,
                        outputs=None
                        if found is None
                        else found.model_dump(mode="json"),
                        note=note or (NO_OUTPUTS if found is None else None),
                    )
                )

    async def expire_test_outputs(self) -> int:
        """上架或被下一位准专家取代满 90 天的：清掉产出正文（定时任务每小时一次）。"""
        async with self.repo.transaction():
            return await self.repo.expire_test_outputs(
                self.now() - timedelta(days=OUTPUTS_KEEP_DAYS)
            )

    async def _progress(self, test_id: uuid.UUID, result: RunResultV1) -> None:
        """还没结论：记下进度；在等人回答的，把问题记进待回答（有人值守）。"""
        async with self.repo.transaction():
            test = await self.repo.get_test(test_id, for_update=True)
            if test is None or test.status not in ACTIVE_TESTS:
                return
            if test.run_id != result.run_id:
                return
            await self.repo.update_test(
                test.id,
                status=status_from_run(result.status),
                report=result.model_dump(mode="json"),
                error=None if test.error == START_PENDING else test.error,
            )
            if result.questions:
                await self.repo.add_questions(
                    test.draft_id,
                    result.run_id,
                    [
                        # 执行许可仅保留进度，作者回原试跑处理。
                        q.model_dump(mode="json") | {"route": first_route(q.kind)}
                        for q in result.questions
                    ],
                )

    async def _finish(
        self,
        test_id: uuid.UUID,
        result: RunResultV1,
        *,
        cancel_reason: str | None = None,
    ) -> None:
        """有了结论：通过的出专家（版本号就是准专家的 x），没通过的准专家记没通过，
        平台出错的准专家回到待测。"""
        test = await self.repo.get_test(test_id)
        if test is None:
            return
        async with self.repo.transaction():
            await self.repo.lock_request(test.request_id)
            test = await self.repo.get_test(test_id, for_update=True)
            assert test is not None
            if test.status not in ACTIVE_TESTS or test.run_id != result.run_id:
                return  # 已经结束了：旧结果不算数
            status = status_from_run(result.status)
            reason = (
                (cancel_reason if result.status == "cancelled" else None)
                or result.error
                or f"runtime: {result.status}"
            )
            if status == "passed":
                draft = await self._locked(test.draft_id)
                version = await self.repo.get_version(
                    test.request_id, draft.request_version
                )
                expected = (
                    sorted(case["case_id"] for case in version.cases) if version else []
                )
                if (
                    not expected
                    or sorted(case.case_id for case in result.cases) != expected
                ):
                    status = "platform_error"
                    reason = "The result cases differ from the submitted test"
            await self.repo.update_test(
                test.id,
                status=status,
                report=result.model_dump(mode="json"),
                finished_at=self.now(),
                error=reason if status == "platform_error" else None,
            )
            if test.mode == "rerun":
                # 公开交付的平台重跑：只记结果给审核员看，不出专家、不动准专家
                # （SDD 0046 第五节）
                pass
            elif status == "passed":
                draft = await self._locked(test.draft_id)
                await self._move(draft, "passed")
                await self.repo.create_expert(
                    ExpertRecord(
                        id=uuid.uuid4(),
                        request_id=test.request_id,
                        version=int(draft.version),
                        draft_id=draft.id,
                        test_id=test.id,
                        created_at=self.now(),
                        # 平台孵化、平台测的平台先交回；其余作者「提交交付」即过
                        # 同意门（SDD 0046 第五节）
                        needs_return=test.mode == "platform"
                        and draft.mode == "platform",
                    )
                )
            elif status == "failed":
                await self._move(await self._locked(test.draft_id), "failed")
            else:
                await self._move(await self._locked(test.draft_id), "pending_test")
            if test.mode == "platform" and status in ("passed", "failed"):
                # 交平台测「这一次」测完了：测试授权结束（平台出错的可以再测）
                for g in await self.repo.list_grants([test.request_id]):
                    if (
                        g.kind == "test"
                        and g.draft_id == test.draft_id
                        and g.status == "active"
                    ):
                        await self.repo.update_grant(
                            g.id, status="ended", ended_at=self.now()
                        )
        await self._wrap_up(test.id)
        await self._evidence(test.id)

    async def _wrap_up(self, test_id: uuid.UUID) -> None:
        """测试结束（清单 v2）：每条用例签的授权撤掉，作者确认过的记成测试集新一版
        （平台重跑的不记：测试集钉住不变）。"""
        test = await self.repo.get_test(test_id)
        if test is None:
            return
        if test.mode == "rerun":
            await self._revoke_machine_grants(test.case_grants)
            return
        if self.test_data is None:
            return
        await self.test_data.revoke(test.case_grants)
        await self.test_data.finish(test)

    async def _revoke_machine_grants(self, grants: Sequence[str]) -> None:
        """重跑签的机器授权：撤（与测试授权同一个撤的接口）；撤不成到期自己失效。"""
        if self.knowbase is None:
            return
        for grant_id in grants:
            try:
                await self.knowbase.revoke_grant(grant_id)
            except AppException:
                pass  # 到期自己失效

    async def stop_rerun(self, test_id: uuid.UUID, reason: str) -> None:
        """先记停跑请求。回执未明只查原运行，不能把本地撤权当作运行方已停。"""
        async with self.repo.transaction():
            test = await self.repo.get_test(test_id, for_update=True)
            if (
                test is None
                or test.status not in ACTIVE_TESTS
                or test.mode != "rerun"
                or test.error == STOP_PENDING
            ):
                return
            await self.repo.update_test(test.id, error=STOP_PENDING)
        request = await self.repo.get_request(test.request_id)
        assert request is not None
        try:
            result = await self.runtimes.cancel(request.runtime, test.run_id)
        except AppException as exc:
            log.warning("rerun stop pending test=%s code=%s", test.id, exc.code)
        else:
            if result.run_id == test.run_id and result.final:
                await self._finish(test.id, result, cancel_reason=reason)
                return
        await self._revoke_machine_grants(test.case_grants)

    # ---------- 测试证据进产出区（0043 第 2.6、4.2 节） ----------
    async def _evidence(self, test_id: uuid.UUID) -> None:
        """测完了（通过、没通过）：结论、数值、判定理由经服务写入路进作者的产出区；
        写不成下一轮后台再写（write_pending_evidence）。"""
        test = await self.repo.get_test(test_id)
        if test is None or self.knowbase is None:
            return
        try:
            await self.write_evidence(test)
        except AppException as exc:
            log.warning("test evidence not written test=%s code=%s", test.id, exc.code)

    async def write_evidence(self, test: TestRecord) -> bool:
        """写一次测试的证据（按（测试, 运行编号）幂等，knowbase 重放回原来那份）。
        没有报告的记一笔「没有可写的」出队；写不成的记次数，按次数往后排（后台补写）。"""
        if (
            self.knowbase is None
            or (test.evidence or {}).get("material_id")
            or test.status not in ("passed", "failed")
        ):
            return False
        if test.report is None:
            async with self.repo.transaction():
                await self.repo.update_test(test.id, evidence={"skipped": "no_report"})
            return False
        request = await self.repo.get_request(test.request_id)
        draft = await self.repo.get_draft(test.draft_id)
        assert request is not None and draft is not None
        body = json.dumps(
            evidence_document(test, draft),
            ensure_ascii=False,
            sort_keys=True,
            indent=2,
        ).encode("utf-8")
        try:
            written = await self.knowbase.write_output(
                beneficiary=request.owner_subject,
                task_ref=f"knowlab-test:{test.id}",
                run_ref=test.run_id,
                name=f"{request.title[:60]} 第 {test.number} 次测试证据.json",
                content=body,
                expert_id=str(request.id),
                expert_version=draft.version,
            )
        except AppException as exc:
            failures = int((test.evidence or {}).get("failures") or 0) + 1
            wait = timedelta(minutes=min(2**failures, 24 * 60))
            async with self.repo.transaction():
                await self.repo.update_test(
                    test.id,
                    evidence={
                        "failures": failures,
                        "code": exc.code[:64],
                        "retry_after": (self.now() + wait).isoformat(),
                    },
                )
            raise
        async with self.repo.transaction():
            await self.repo.update_test(test.id, evidence=written)
        return True

    async def write_pending_evidence(self, limit: int = 50) -> int:
        """后台补写：测完了、证据还没进产出区的。一个出错不挡别的。"""
        if self.knowbase is None:
            return 0
        done = 0
        for test in await self.repo.tests_without_evidence(self.now(), limit):
            try:
                done += await self.write_evidence(test)
            except AppException as exc:
                log.warning(
                    "test evidence not written test=%s code=%s", test.id, exc.code
                )
        return done

    # ---------- 公开交付的平台重跑（SDD 0046 第五节；decisions ⑯） ----------
    async def start_rerun(
        self,
        delivery: DeliveryRecord,
        *,
        starter: str,
        timeout_seconds: int,
        budget: Decimal | None = None,
    ) -> TestRecord:
        """平台发起重跑：在作者的账号下、作者那次自助测试用的电脑与目录、用作者的 key
        跑（decisions ⑯），费用上限是作者交审时设的。测的是这一版专家的准专家、这一版
        创意的用例，带那次自助测试确认过的测试集（钉住不变）；凭作者交审时留的
        `platform:knowlab:rerun:<交付过程>` 另签机器授权，不复活旧授权
        （0043 第 2.7 节）。全程事件记在运行方 knowbench，作者改不了。"""
        expert = await self.repo.get_expert(delivery.expert_id)
        assert expert is not None and expert.test_id is not None
        reviewed = await self.repo.get_test(expert.test_id)
        draft = await self.repo.get_draft(expert.draft_id)
        request = await self.repo.get_request(delivery.request_id)
        assert reviewed is not None and draft is not None and request is not None
        await require_process(
            self.knowbase, delivery, request.owner_subject, rerun=True
        )
        _require_testable_manifest(draft.manifest)
        if reviewed.environment_id is None or reviewed.workspace_root is None:
            raise _conflict(
                "The reviewed test has no computer to run on", "author_has_no_computer"
            )
        if delivery.budget_limit is None:
            raise _conflict("The author set no budget for the rerun", "not_authorised")
        # 这一次能花的：作者设的上限减去之前几次已花的（按一次交付累计）
        limit = delivery.budget_limit if budget is None else budget
        await require_model_key(self.runtimes, request)
        version = await self.repo.get_version(draft.request_id, draft.request_version)
        assert version is not None
        test_set = await self.repo.get_test_set(
            request.id, from_test_id=reviewed.id
        ) or (
            await self.repo.get_test_set(request.id, version=reviewed.test_set_version)
            if reviewed.test_set_version is not None
            else None
        )
        async with self.repo.transaction():
            await self.repo.lock_request(request.id)
            tests = await self.repo.list_tests(request_ids=[request.id])
            if any(t.status in ACTIVE_TESTS for t in tests):
                raise _conflict(
                    "Another test of this knowbot is running", "test_running"
                )
            test_id = uuid.uuid4()
            run = _test_request(
                {
                    "contract": CONTRACT,
                    "run_id": f"knowlab-test-{test_id}",
                    "owner_subject": request.owner_subject,
                    "manifest": draft.manifest,
                    "cases": cases_for_test(version.cases, request.case_answers, draft),
                    "budget": {"limit": f"{limit:.2f}"},
                    "timeout_seconds": timeout_seconds,
                    "max_wait_seconds": MAX_WAIT_SECONDS,
                    "runner": {
                        "kind": "user",
                        "environment_id": reviewed.environment_id,
                        "workspace_root": reviewed.workspace_root,
                    },
                }
            )
            test = await self.repo.create_test(
                TestRecord(
                    id=test_id,
                    request_id=request.id,
                    number=max((t.number for t in tests), default=0) + 1,
                    draft_id=draft.id,
                    status="queued",
                    run_id=run.run_id,
                    started_at=self.now(),
                    budget_limit=f"{limit:.2f}",
                    timeout_seconds=timeout_seconds,
                    started_by=starter,
                    mode="rerun",
                    environment_id=reviewed.environment_id,
                    workspace_root=reviewed.workspace_root,
                    test_set_version=None if test_set is None else test_set.version,
                )
            )
        grants: list[str] = []
        if test_set is not None:
            try:
                cases = await self._rerun_cases(
                    request,
                    delivery,
                    [c.model_dump(mode="json") for c in run.cases],
                    test_set.cases,
                    grants,
                    run_id=run.run_id,
                    ttl_seconds=min(
                        GRANT_MAX_SECONDS,
                        timeout_seconds + MAX_WAIT_SECONDS + GRANT_MARGIN_SECONDS,
                    ),
                )
            except AppException as exc:
                await self._end_on_platform(test.id, f"rerun grant refused: {exc.code}")
                await self._revoke_machine_grants(grants)
                raise
            run = run.model_copy(
                update={"cases": tuple(RunCase.model_validate(c) for c in cases)}
            )
            async with self.repo.transaction():
                await self.repo.update_test(test.id, case_grants=grants)
        try:
            current = await self.repo.get_delivery(delivery.id)
            if (
                not current
                or not reviewing(current)
                or current.rerun_test_id != delivery.rerun_test_id
            ):
                raise _conflict("This delivery changed", "delivery_state")
            await require_process(
                self.knowbase, current, request.owner_subject, rerun=True
            )
        except AppException as exc:
            await self._end_on_platform(test.id, f"start refused: {exc.code}")
            await self._revoke_machine_grants(grants)
            raise
        try:
            result = await self.runtimes.start(request.runtime, run)
        except AppException as exc:
            log.warning("rerun start pending test=%s code=%s", test.id, exc.code)
            result = None
        if result is None or result.run_id != test.run_id:
            async with self.repo.transaction():
                current_test = await self.repo.get_test(test.id, for_update=True)
                if (
                    current_test
                    and current_test.status == "queued"
                    and not current_test.error
                ):
                    await self.repo.update_test(test.id, error=START_PENDING)
        elif result.final:
            await self._finish(test.id, result)
        else:
            await self._progress(test.id, result)
        started = await self.repo.get_test(test.id)
        assert started is not None
        return started

    async def _rerun_cases(
        self,
        request: RequestRecord,
        delivery: DeliveryRecord,
        cases: list[dict[str, Any]],
        pinned: dict[str, Any],
        grants: list[str],
        *,
        run_id: str,
        ttl_seconds: int,
    ) -> list[dict[str, Any]]:
        """测试集里有的用例，每条签一张机器授权：作者展示给 knowlab 的那几份改凭
        交审时留的重跑依据，公开原件、引用照旧凭它们自己（knowbase 的机器重跑授权
        认这三种）。"""
        if self.knowbase is None:
            raise ServiceUnavailableError(
                "knowbase is not configured", code="knowbase_unconfigured"
            )
        from app.application.services.knowbot_test_data import case_data

        rerun = delivery_basis("rerun", delivery.id)
        out: list[dict[str, Any]] = []
        # 每签一张记进 grants（调用方的那一份）：中途出错，已签的由调用方一起撤
        for case in cases:
            items = list(
                (pinned.get(str(case.get("case_id"))) or {}).get("items") or []
            )
            if not items:
                out.append(case)
                continue
            pins = [
                {**item, "basis": "platform", "basis_ref": rerun}
                if item.get("basis", "display") == "display"
                else item
                for item in items
            ]
            asked = [
                {
                    k: pin[k]
                    for k in (
                        "material_id",
                        "version_no",
                        "sha256",
                        "rendition_kind",
                        "rendition_no",
                        "rendition_sha256",
                        "basis",
                        "basis_ref",
                    )
                    if pin.get(k) is not None
                }
                for pin in pins
            ]
            grant_id = await self.knowbase.machine_grant(
                owner=request.owner_subject,
                ref=f"{run_id}:{case.get('case_id')}"[:255],
                items=asked,
                ttl_seconds=ttl_seconds,
                # 一条用例可能全是公开原件、引用（「财务分析与预测」就是），没有凭平台
                # 同意的项：过程照这里记，撤过程时一并撤
                platform_use=rerun,
            )
            grants.append(grant_id)
            # 交给运行方的照旧是测试集里那几份（契约 knowbot-test-run/v1 的 PinnedInput
            # 不认 platform 依据）；读的时候凭的是这张机器授权
            out.append({**case, "data": case_data(items, grant_id)})
        return out

    async def _end_on_platform(self, test_id: uuid.UUID, error: str) -> None:
        """平台出错结束这一次：测试记平台出错，准专家回到待测（再测是新编号）。"""
        async with self.repo.transaction():
            test = await self.repo.get_test(test_id, for_update=True)
            if test is None or test.status not in ACTIVE_TESTS:
                return
            await self.repo.update_test(
                test.id, status="platform_error", error=error, finished_at=self.now()
            )
            if test.mode == "rerun":
                return  # 重跑不动准专家
            draft = await self._locked(test.draft_id)
            if draft.status == "testing":
                await self._move(draft, "pending_test")

    async def reset_stuck(self, test_id: str) -> None:
        """在跑的超过超时（再宽限 5 分钟）还没结论：记平台出错（超时）结束这一次。"""
        test, request = await self.test_with_request(test_id)
        if test.status not in ACTIVE_TESTS:
            raise _conflict("Only a running test is ended", "test_state")
        # 等人回答的时间不计入超时：加上已经等的；正在等的，再给足最长等待
        report = test.report or {}
        waited = int(report.get("waited_seconds") or 0)
        if report.get("status") == "waiting":
            waited += MAX_WAIT_SECONDS
        deadline = (
            test.started_at
            + timedelta(seconds=(test.timeout_seconds or 0) + waited)
            + STUCK_GRACE
        )
        if self.now() < deadline:
            raise _conflict("The test is still within its time", "not_stuck")
        result = await self.runtimes.status(request.runtime, test.run_id)
        if result.run_id != test.run_id:
            raise _conflict("The runtime answered another run", "run_mismatch")
        if not result.final:
            result = await self.runtimes.cancel(request.runtime, test.run_id)
            if result.run_id != test.run_id or not result.final:
                raise _conflict(
                    "Stopping this run is unconfirmed", "test_stop_unconfirmed"
                )
        await self._finish(test.id, result, cancel_reason="timed out")
        await self._collect_outputs(test, request, result)


def evidence_document(test: TestRecord, draft: DraftRecord) -> dict[str, Any]:
    """测试证据（0043 第 2.6、4.2 节）：结论、数值、判定理由，只增不改。

    数值是各条验收判到的对错与没过的那几条的说明（「哪一格、说了多少、实际多少」，
    契约 knowbot-test-run/v1 的 details），不带成稿与原始产出（原始产出留在作者本地）。
    自助测的是自报，过门时平台重跑核（0043 第 2.6 节）。
    """
    report = test.report or {}
    return {
        "kind": "knowlab-test-evidence",
        "test": {
            "number": test.number,
            "mode": test.mode,
            "status": test.status,
            "run_id": test.run_id,
            "started_at": test.started_at.isoformat(),
            "finished_at": None
            if test.finished_at is None
            else test.finished_at.isoformat(),
            "test_set_version": test.test_set_version,
        },
        "draft": {"version": draft.version, "revision": draft.revision},
        "cost": report.get("cost"),
        "cases": [
            {
                "case_id": c.get("case_id"),
                "verdict": c.get("status"),
                "expectations": list(c.get("expectations") or []),
                "steps": [
                    {
                        "step_id": st.get("step_id"),
                        "accepted": st.get("accepted"),
                        "failed_checks": list(st.get("failed_checks") or []),
                        "details": list(st.get("details") or []),
                    }
                    for st in c.get("steps") or []
                    if isinstance(st, dict)
                ],
                "note": c.get("note"),
            }
            for c in report.get("cases") or []
            if isinstance(c, dict)
        ],
    }
