"""创意到专家的接口（SDD 0027、0037）。代码里仍叫 request、draft、knowbot。

用户可在工坊孵化方法，并查看本人展示给 KnowLab 的知识库资料。

管理端按当前经办岗位核验，左边栏
「受理 · 孵化 · 测试 · 交付」：每栏的大类列表与「等我们」的数；受理（写受理单）、孵化
（选受理了的版本贴清单、请用户审核、核出处）、测试（发起 = 新编号、刷新、判定卡住 = 平台
出错）、交付（交回、运营审核、交 knowmart 与重试、全部专家、停用）。补充方法只读。
管理端只看得到平台模式的准专家、测试与它们的问题（SDD 0046 第四节）：自助的准专家、
工作稿、AI 孵化的各轮与缺口、自助测试与报告不列，按编号来也是 404。平台测试也在作者的
账号下、他的电脑上跑（decisions ⑯）。

详情只展示本次经办事项内的摘要与记录。身份依赖写在服务前面：
先认人，再开数据库会话。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import replace
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import (
    BadRequestError,
    ForbiddenError,
    NotFoundError,
    ServiceUnavailableError,
)
from app.application.ports.knowbots import DraftRecord
from app.application.services.formal_methods import FormalMethodService
from app.application.services.knowbot_board import (
    KnowbotBoard,
    Life,
    acceptance_items,
    delivery_items,
    incubation_items,
    lab_test_items,
    light_items,
    timeline,
)
from app.application.services.knowbot_deliveries import KnowbotDeliveryService
from app.application.services.knowbot_experts import (
    KnowbotExpertService,
    shown_to_author,
    stage_of,
)
from app.application.services.knowbot_incubation import (
    KnowbotIncubationService,
)
from app.application.services.knowbot_manual_release import (
    KnowbotManualReleaseService,
    release_view,
)
from app.application.services.knowbot_methods import (
    method_version_view,
)
from app.application.services.knowbot_platform import KnowbotPlatformService
from app.application.services.knowbot_proposals import KnowbotProposalService
from app.application.services.knowbot_questions import AnswerIn, KnowbotQuestionService
from app.application.services.knowbot_service import KnowbotCreationService, parse_id
from app.application.services.knowbot_workdraft import KnowbotWorkdraftService
from app.application.services.lab_desk import (
    AssignmentChange,
    Item,
    LabDesk,
    changed,
    unavailable,
)
from app.application.services.method_drafts import (
    BindGapResolutionIn,
    CreateMethodDraftIn,
    CreateMethodVariantIn,
    InjectSharedSupplyIn,
    MethodDraftService,
    RebindVariantsIn,
    SpawnGapChildIn,
    StudioEdit,
)
from app.application.services.program_reviews import ProgramReviews
from app.application.services.studio_copies import CopyBasis, working_copy
from app.bootstrap.knowbots import (
    formal_method_service,
    knowbot_board,
    knowbot_delivery_service,
    knowbot_expert_service,
    knowbot_incubation_service,
    knowbot_platform_service,
    knowbot_proposal_service,
    knowbot_question_service,
    knowbot_service,
    knowbot_workdraft_service,
    method_draft_service,
)
from app.domain.classification import Filter
from app.domain.knowbots.delivery import (
    CATEGORY_CODES,
    DeliveryReviewIn,
)
from app.domain.knowbots.formal_method_admission import (
    FreezeFormalMethod,
    ValidateFormalMethod,
)
from app.domain.knowbots.formal_method_execution import (
    CancelFormalExecution,
    DecideFormalExecution,
    ExecuteFormalMethod,
    PrepareBranchReview,
    ReceiveBranch,
    ReviewFormalModels,
)
from app.domain.knowbots.lifecycle import (
    AcceptanceIn,
    StopIn,
)
from app.domain.knowbots.manual_release import ManualReleaseDecision
from app.domain.knowbots.platform_grants import (
    GrantImpact,
    GrantWithdrawal,
    LightAcceptanceIn,
)
from app.domain.knowbots.program_review import (
    ProgramDecision,
    ReviewChoice,
    SuggestProgram,
)
from app.domain.knowbots.selection import NodeEdit
from app.domain.knowbots.test_run import AuthorPermissionDecision
from app.domain.knowbots.workdraft import STEP_ID, MethodTemplate
from app.domain.security import Principal
from app.domain.security.staff_policy import PAGES
from app.infrastructure.external.author_method import (
    ClassifyVersion,
    classification,
    specialty_options,
)
from app.infrastructure.external.lab_relationship import check_lab_relationship
from app.infrastructure.repositories.knowbots import SqlKnowlabRepository
from app.infrastructure.security.staff import check_case
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.endpoints.knowbot_views import (
    delivery_view,
    draft_view,
    expert_view,
    grant_view,
    incubation_view,
    life_view,
    outputs_view,
    proposal_view,
    question_view,
    test_view,
    version_view,
    workdraft_view,
)
from app.interfaces.http.middleware.auth import (
    get_web_current_user,
    require_knowlab_admin,
)

CONTRACT_VERSION = 1
log = logging.getLogger(__name__)
NO_STORE = {"Cache-Control": "no-store"}

web_router = APIRouter(prefix="/web/v1", tags=["Knowbot creation"])
admin_router = APIRouter(prefix="/admin/v1", tags=["Knowbot creation (admin)"])


def service(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> KnowbotCreationService:
    return knowbot_service(session)


def manual_release_service(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> KnowbotManualReleaseService:
    return KnowbotManualReleaseService(SqlKnowlabRepository(session))


def expert_service(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> KnowbotExpertService:
    return knowbot_expert_service(session)


def board_service(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> KnowbotBoard:
    return knowbot_board(session)


def delivery_service(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> KnowbotDeliveryService:
    return knowbot_delivery_service(session)


def question_service(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> KnowbotQuestionService:
    return knowbot_question_service(session)


def workdraft_service(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> KnowbotWorkdraftService:
    return knowbot_workdraft_service(session)


def formal_service(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> FormalMethodService:
    return formal_method_service(session)


def draft_v2_service(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> MethodDraftService:
    return method_draft_service(session)


def proposal_service(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> KnowbotProposalService:
    return knowbot_proposal_service(session)


def platform_service(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> KnowbotPlatformService:
    return knowbot_platform_service(session)


def incubation_service(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> KnowbotIncubationService:
    return knowbot_incubation_service(session)


ManualReleases = Annotated[KnowbotManualReleaseService, Depends(manual_release_service)]
Service = Annotated[KnowbotCreationService, Depends(service)]
Platform = Annotated[KnowbotPlatformService, Depends(platform_service)]
Proposals = Annotated[KnowbotProposalService, Depends(proposal_service)]
Incubations = Annotated[KnowbotIncubationService, Depends(incubation_service)]
Workdrafts = Annotated[KnowbotWorkdraftService, Depends(workdraft_service)]
FormalMethods = Annotated[FormalMethodService, Depends(formal_service)]
MethodDrafts = Annotated[MethodDraftService, Depends(draft_v2_service)]
Experts = Annotated[KnowbotExpertService, Depends(expert_service)]
Deliveries = Annotated[KnowbotDeliveryService, Depends(delivery_service)]
Board = Annotated[KnowbotBoard, Depends(board_service)]
Questions = Annotated[KnowbotQuestionService, Depends(question_service)]
User = Annotated[Principal, Depends(get_web_current_user)]
Admin = Annotated[Principal, Depends(require_knowlab_admin)]
ItemId = Annotated[str, Path(max_length=64)]
VersionNo = Annotated[int, Path(ge=1, le=100000)]


def _ok(body: Mapping[str, object], status_code: int = 200) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"contract_version": CONTRACT_VERSION, **body},
        headers=NO_STORE,
    )


def _brief(life: Life, *, admin: bool) -> dict[str, Any]:
    """列表里每一条都带上它属于哪个名称。"""
    brief: dict[str, Any] = {
        "request_id": str(life.request.id),
        "title": life.request.title,
    }
    if admin:
        brief["owner_subject"] = life.request.owner_subject
    return brief


async def _detail(
    life: Life, svc: KnowbotCreationService, *, admin: bool
) -> dict[str, Any]:
    now = svc.now()
    return life_view(life, admin=admin) | {
        # 现在的孵化是自助还是平台；作者给平台的授权（SDD 0046 第四节）
        "incubation_mode": life.request.incubation_mode,
        # 从 knowbench 转来的：来源与用户的模型直接答过的回答（只算提议）。管理端只在
        # 孵化授权在效的平台孵化时给（operator_view 已清掉）；没有创意版本时不给后两项
        "origin": life.request.origin if life.versions else None,
        "grants": [grant_view(g, now, admin=admin) for g in life.grants],
        "versions": [version_view(v, life, admin=admin) for v in life.versions],
        "drafts": [draft_view(d, life, admin=admin) for d in life.drafts],
        "tests": [test_view(t, life, admin=admin) for t in life.tests],
        "experts": [
            expert_view(e, life, admin=admin)
            for e in life.experts
            if admin or shown_to_author(e)
        ],
        "timeline": timeline(life, for_user=not admin),
    }


# ---------- web端（用户） ----------


class AnswerBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    option_id: str | None = Field(default=None, max_length=64)
    text: str | None = Field(default=None, max_length=4000)

    def given(self) -> AnswerIn:
        return AnswerIn(option_id=self.option_id, text=self.text)


# ---------- web端：AI 孵化的一轮（专家孵化方案第八、九节） ----------
class IncubationIn(BaseModel):
    """发起一轮：起草（draft）或按我的一句话改（revise，可以指定一步）；费用上限我设，
    电脑与目录不给就用上次的。"""

    model_config = ConfigDict(extra="forbid")
    selection_revision: int = Field(ge=1)
    node_edit: NodeEdit | None = None
    action: Literal["draft", "revise"]
    instruction: str | None = Field(default=None, min_length=1, max_length=4000)
    budget_limit: str = Field(pattern=r"^[0-9]{1,6}(\.[0-9]{1,2})?$")
    environment_id: str | None = Field(default=None, pattern=r"^[0-9a-f-]{36}$")
    workspace_root: str | None = Field(default=None, min_length=1, max_length=1024)


async def studio_request(
    principal: User, incubations: Incubations, request_id: ItemId
) -> str:
    row = await incubations.repo.get_workdraft(parse_id(request_id, "request"))
    if (
        row is None
        or row.owner_subject != principal.subject
        or row.method_id is None
        or row.draft_contract is None
    ):
        raise NotFoundError("No such studio draft", code="method_draft_not_found")
    return request_id


StudioRequest = Annotated[str, Depends(studio_request)]


@web_router.get("/knowbot-requests/{request_id}/workdraft/computers")
async def incubation_computers(
    principal: User, incubations: Incubations, request_id: StudioRequest
) -> JSONResponse:
    """AI 孵化选电脑：我接入过的电脑与上次用的那台与目录。"""
    return _ok(await incubations.computers(principal.subject, request_id))


@web_router.get("/knowbot-requests/{request_id}/workdraft/incubations")
async def my_incubations(
    principal: User, incubations: Incubations, request_id: StudioRequest
) -> JSONResponse:
    """这个名称的各轮（第几轮、状态、花费），第一轮在前。"""
    found = await incubations.rounds(principal.subject, request_id)
    return _ok({"incubations": [incubation_view(r) for r in found]})


@web_router.post("/knowbot-requests/{request_id}/workdraft/incubations")
async def start_incubation(
    principal: User,
    body: IncubationIn,
    incubations: Incubations,
    request_id: StudioRequest,
) -> JSONResponse:
    """发起一轮（「AI 起草」「让 AI 改…」）：在我的电脑上、用我的 key 跑，费用上限我设。
    这份工作稿已有一轮在跑回 409 incubation_running；没有可用的电脑回 409
    author_has_no_computer。"""
    record = await incubations.start(
        principal.subject,
        request_id,
        action=body.action,
        instruction=body.instruction,
        budget_limit=body.budget_limit,
        environment_id=body.environment_id,
        workspace_root=body.workspace_root,
        selection_revision=body.selection_revision,
        node_edit=body.node_edit,
    )
    return _ok(
        {"incubation": incubation_view(record, await incubations.gaps(record))},
        status_code=201,
    )


class ConfirmSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=0)
    method_id: UUID
    cases: dict[str, list[str]] = Field(max_length=16)
    template: MethodTemplate
    step_text: dict[str, str] = Field(max_length=16)
    confirmed: Literal[True]
    confirm_brief: bool = False


@web_router.post(
    "/knowbot-requests/{request_id}/workdraft/incubations/{incubation_id}/confirm-selection"
)
async def confirm_selection(
    principal: User,
    request_id: StudioRequest,
    incubation_id: ItemId,
    body: ConfirmSelection,
    incubations: Incubations,
):
    from app.application.services.incubation_selection import SelectionService

    request, record = await incubations.mine(
        principal.subject, request_id, incubation_id
    )
    service = SelectionService(incubations.repo, incubations.runtimes)
    found = await service.confirm(principal.subject, request, record, body)
    return _ok({"revision": found.revision})


@web_router.get("/knowbot-requests/{request_id}/workdraft/incubations/{incubation_id}")
async def my_incubation(
    principal: User,
    incubations: Incubations,
    request_id: StudioRequest,
    incubation_id: ItemId,
) -> JSONResponse:
    """一轮：状态与交回的建议（每条的出处、核得上没有、我怎么处理的）、缺口、自查。"""
    _, record = await incubations.mine(principal.subject, request_id, incubation_id)
    return _ok({"incubation": incubation_view(record, await incubations.gaps(record))})


@web_router.post(
    "/knowbot-requests/{request_id}/workdraft/incubations/{incubation_id}/refresh"
)
async def refresh_incubation(
    principal: User,
    incubations: Incubations,
    request_id: StudioRequest,
    incubation_id: ItemId,
) -> JSONResponse:
    """刷新一次（页面轮询）：没结束的问一次运行方，成了的存交回、核出处、缺口进待办。"""
    record = await incubations.refresh(principal.subject, request_id, incubation_id)
    return _ok({"incubation": incubation_view(record, await incubations.gaps(record))})


@web_router.post(
    "/knowbot-requests/{request_id}/workdraft/incubations/{incubation_id}/cancel"
)
async def cancel_incubation(
    principal: User,
    incubations: Incubations,
    request_id: StudioRequest,
    incubation_id: ItemId,
) -> JSONResponse:
    """取消没结束的一轮。"""
    record = await incubations.cancel(principal.subject, request_id, incubation_id)
    return _ok({"incubation": incubation_view(record, await incubations.gaps(record))})


class TakeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=1, max_length=200)


class StartTestIn(BaseModel):
    """运营发起平台测试：只给超时；费用上限是作者在授权里设的（decisions ⑯）。"""

    model_config = ConfigDict(extra="forbid")
    timeout_seconds: int = Field(ge=60, le=86400)


Column = Literal["acceptance", "incubation", "tests", "delivery"]


def _desk(board: KnowbotBoard, admin: Principal) -> LabDesk:
    def can_review(delivery_id: UUID) -> bool:
        try:
            check_case(admin, "review_delivery", {"delivery_id": str(delivery_id)})
        except ForbiddenError:
            return False
        return True

    return LabDesk(board, admin, check_lab_relationship, can_review)


async def _assignment(desk: LabDesk, request: Request, *, write: bool) -> Item:
    try:
        return await desk.require(
            request.path_params,
            write=write,
            operation=request.scope["endpoint"].__name__,
            assignment=request.headers.get("X-Lab-Assignment"),
        )
    except ValueError:
        raise unavailable() from None


async def _studio_request(desk: LabDesk, item: Item) -> bool:
    row = await desk.repo.get_workdraft(item.life.request.id)
    return bool(
        (row and row.method_id)
        or item.life.request.idea.get("kind") == "method_contract_v2"
    )


async def assigned_admin(admin: Admin, board: Board, request: Request) -> Principal:
    desk = _desk(board, admin)
    item = await _assignment(desk, request, write=request.method != "GET")
    if request.scope["endpoint"].__name__ in {
        "operator_preview",
        "operator_publish",
        "operator_rounds",
        "operator_round",
    } and await _studio_request(desk, item):
        raise unavailable()
    return admin


async def workdraft_assignment(
    admin: Admin, board: Board, request: Request
) -> tuple[LabDesk, Item, bool]:
    desk = _desk(board, admin)
    item = await _assignment(desk, request, write=False)
    studio = await _studio_request(desk, item)
    if not studio and request.method != "GET":
        if await _assignment(
            desk, request, write=True
        ) != item or await _studio_request(desk, item):
            raise changed()
    return desk, item, studio


AssignedDraft = Annotated[tuple[LabDesk, Item, bool], Depends(workdraft_assignment)]


Assigned = Annotated[Principal, Depends(assigned_admin)]


@admin_router.get("/knowbot-assignments")
async def lab_queue(
    admin: Admin,
    board: Board,
    view: Literal["mine", "available", "supervise"] = "mine",
    column: Column | None = None,
    request_id: UUID | None = None,
    kind: Literal["incubate", "test", "rules", "return", "review", "retry"]
    | None = None,
    due: Literal["dated", "undated"] | None = None,
    assigned: bool | None = None,
    after: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 8,
) -> JSONResponse:
    """Dashboard and stage pages. Re-check eligibility on every cursor request."""
    desk = _desk(board, admin)
    if (view == "supervise") != desk.manager:
        raise unavailable()
    rows = await desk.items(
        assigned_only=view == "mine",
        after=after,
        limit=limit + 1,
        match=lambda i: (
            (column is None or column == i.stage)
            and (request_id is None or i.life.request.id == request_id)
            and (kind is None or kind == i.kind)
            and (due is None or (due == "dated") == (i.deadline is not None))
            and (assigned is None or assigned == i.assigned(board.now()))
        ),
    )
    now = board.now()
    page = rows[:limit]
    return _ok(
        {
            "items": [
                i.summary(now)
                | (
                    {"target": i.target(), "title": i.life.request.title}
                    if view == "mine"
                    else {}
                )
                for i in page
            ],
            "next": str(page[-1].id) if len(rows) > limit else None,
            "verification_pending": desk.awaiting_verification and request_id is None,
        }
    )


@admin_router.post("/knowbot-assignments/{request_id}")
async def change_assignment(
    admin: Admin, board: Board, request_id: UUID, body: AssignmentChange
) -> JSONResponse:
    event = await _desk(board, admin).change(request_id, body)
    return _ok({"operation_id": str(event.operation_id), "revision": event.revision})


@admin_router.get("/knowbot-counts")
async def counts(admin: Admin, board: Board) -> JSONResponse:
    mine = await _desk(board, admin).mine()
    return _ok(
        {
            "counts": {
                key: sum(i.stage == key for i in mine)
                for key, allowed in PAGES.items()
                if admin.roles[0] in allowed
            }
        }
    )


@admin_router.get("/knowbot-board/{column}")
async def board_column(
    admin: Admin,
    board: Board,
    column: Column,
    target: Annotated[str | None, Query(max_length=96)] = None,
    item_id: UUID | None = None,
) -> JSONResponse:
    # Legacy links without an ID can resolve only one matching assignment.
    assigned = await _desk(board, admin).mine(
        match=lambda i: (
            i.stage == column
            and i.kind != "rules"
            and (item_id is None or i.id == item_id)
            and (target is None or i.target() == target)
        )
    )
    if len(assigned) != 1:
        return _ok({"column": column, "items": []})
    selected = assigned[0]
    lives = [selected.life]
    items: list[dict[str, Any]] = []
    if column == "acceptance":
        for category, life, version in acceptance_items(lives):
            found = next(v for v in life.versions if v.version == version)
            items.append(
                _brief(life, admin=True)
                | {"category": category, "acceptance_kind": "formal"}
                | version_view(found, life, admin=True)
            )
        # 轻受理：作者交平台测的准专家（SDD 0046 第四节）
        now = board.now()
        for category, life, draft, grant in light_items(lives):
            items.append(
                _brief(life, admin=True)
                | {
                    "category": category,
                    "acceptance_kind": "light",
                    "draft": draft_view(draft, life, admin=True) | {"rule_sources": []},
                    "grant": grant_view(grant, now, admin=True),
                }
            )
    elif column == "incubation":
        for category, life, draft in incubation_items(lives):
            items.append(
                _brief(life, admin=True)
                | {
                    "category": category,
                    "latest_version": life.request.latest_version,
                    "latest_accepted": life.latest_accepted(),
                    "draft": None
                    if draft is None
                    else draft_view(draft, life, admin=True),
                }
            )
    elif column == "tests":
        for category, life, item in lab_test_items(lives):
            view = (
                {"draft": draft_view(item, life, admin=True), "test": None}
                if isinstance(item, DraftRecord)
                else {"draft": None, "test": test_view(item, life, admin=True)}
            )
            items.append(_brief(life, admin=True) | {"category": category} | view)
    else:
        for category, life, expert in delivery_items(lives):
            items.append(
                _brief(life, admin=True)
                | {"category": category}
                | expert_view(expert, life, admin=True)
            )
    if column == "acceptance":
        assert selected.event
        for row in items:
            row["assignment"] = str(selected.event.operation_id)
    for row in items:
        row["item_id"] = str(selected.id)
        if column == "tests" and row["draft"]:
            row["draft"]["rule_sources"] = []
    return _ok({"column": column, "items": items})


@admin_router.get("/knowbot-requests/{request_id}")
async def request_detail(
    admin: Admin,
    svc: Service,
    board: Board,
    request_id: ItemId,
    item_id: UUID | None = None,
) -> JSONResponse:
    """Never combine multiple mandates on a shared application into one response."""
    try:
        rid = UUID(request_id)
    except ValueError:
        raise unavailable() from None
    matches = await _desk(board, admin).mine(
        rid, match=lambda i: item_id is None or i.id == item_id
    )
    if len(matches) > 1:
        raise changed()
    if not matches:
        raise unavailable()
    item = matches[0]
    detail = await _detail(item.life, svc, admin=True)
    if item.stage == "delivery":
        # Delivery needs the conclusion and the test number only.
        for test in detail["tests"]:
            for key in (
                "run_id",
                "budget_limit",
                "timeout_seconds",
                "started_by",
                "error",
                "progress",
                "run_status",
                "run_running_since",
                "run_blocked",
                "test_set_version",
                "evidence",
                "report",
            ):
                test[key] = None
    if item.kind == "test":
        for draft in detail["drafts"]:
            draft["rule_sources"] = []
    return _ok(detail)


@admin_router.post("/knowbot-requests/{request_id}/versions/{version}/acceptance")
async def accept(
    admin: Assigned,
    body: AcceptanceIn,
    svc: Service,
    request_id: ItemId,
    version: VersionNo,
) -> JSONResponse:
    """给创意的这一版写受理单：三样逐条记；不受理写理由。写了不改。"""
    found = await svc.accept(request_id, version, body, admin.subject)
    return _ok(
        {"request_id": str(found.request_id), "version": found.version},
        status_code=201,
    )


# ---------- 管理端：平台孵化的工作稿（专家孵化方案第十二节） ----------
class ProposalItemIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1, max_length=200)
    op: Literal["set", "add", "remove", "move"]
    value: Any = None
    reason: str = Field(min_length=1, max_length=1000)


class ProposalsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    proposals: list[ProposalItemIn] = Field(min_length=1, max_length=50)


class OperatorRoundIn(BaseModel):
    """运营发起一轮：起草或按一句话改；上限、电脑都按作者的（decisions ⑯）。"""

    model_config = ConfigDict(extra="forbid")
    action: Literal["draft", "revise"]
    instruction: str | None = Field(default=None, min_length=1, max_length=4000)
    step_id: str | None = Field(default=None, pattern=STEP_ID)


async def _operator_workdraft(
    request_id: str, workdrafts: KnowbotWorkdraftService, props: KnowbotProposalService
) -> dict[str, Any]:
    request, found, proposals = await props.operator_view(request_id)
    return workdraft_view(request, found, await workdrafts.origins(found)) | {
        "proposals": [proposal_view(p, admin=True) for p in proposals]
    }


@admin_router.get("/knowbot-requests/{request_id}/workdraft")
async def operator_workdraft(
    access: AssignedDraft,
    workdrafts: Workdrafts,
    props: Proposals,
    request_id: ItemId,
    methods: FormalMethods,
) -> JSONResponse:
    desk, item, studio = access
    if studio:
        return _ok(await ProgramReviews(methods).operator(desk, item))
    return _ok(await _operator_workdraft(request_id, workdrafts, props))


@admin_router.post("/knowbot-requests/{request_id}/workdraft/proposals")
async def propose(
    access: AssignedDraft,
    body: ProposalsIn | SuggestProgram,
    workdrafts: Workdrafts,
    props: Proposals,
    request_id: ItemId,
    methods: FormalMethods,
) -> JSONResponse:
    desk, item, studio = access
    if isinstance(body, SuggestProgram):
        if not studio:
            raise unavailable()
        return _ok(
            await ProgramReviews(methods).operator(desk, item, suggestion=body), 201
        )
    if studio:
        raise unavailable()
    await props.propose(
        request_id,
        desk.actor.subject,
        [p.model_dump(mode="json") for p in body.proposals],
    )
    return _ok(await _operator_workdraft(request_id, workdrafts, props), 201)


@admin_router.post(
    "/knowbot-requests/{request_id}/workdraft/proposals/{proposal_id}/withdraw"
)
async def withdraw_proposal(
    access: AssignedDraft,
    workdrafts: Workdrafts,
    props: Proposals,
    request_id: ItemId,
    proposal_id: ItemId,
    methods: FormalMethods,
) -> JSONResponse:
    desk, item, studio = access
    if studio:
        return _ok(
            await ProgramReviews(methods).operator(
                desk, item, withdraw=parse_id(proposal_id, "proposal")
            )
        )
    await props.withdraw(request_id, proposal_id)
    return _ok(await _operator_workdraft(request_id, workdrafts, props))


@admin_router.get("/knowbot-requests/{request_id}/workdraft/preview")
async def operator_preview(
    _: Assigned, workdrafts: Workdrafts, request_id: ItemId
) -> JSONResponse:
    """编出的清单与出不了版本的地方（不出版本）。"""
    manifest, problems, version, token = await workdrafts.operator_preview(request_id)
    return _ok(
        {
            "version": version,
            "preview_token": token,
            "manifest": manifest,
            "problems": [{"path": p.path, "message": p.message} for p in problems],
        }
    )


class OperatorPublishIn(BaseModel):
    preview_token: str = Field(pattern=r"^[a-f0-9]{64}$")


@admin_router.post("/knowbot-requests/{request_id}/workdraft/publish")
async def operator_publish(
    _: Assigned, workdrafts: Workdrafts, request_id: ItemId, body: OperatorPublishIn
) -> JSONResponse:
    """平台模式出一版（decisions 10-29）：准专家记平台；最新一版创意要正式受理过，
    出处照样只认作者原话与作者接受的。"""
    draft = await workdrafts.operator_publish(request_id, body.preview_token)
    return _ok(
        {
            "draft_id": str(draft.id),
            "version": draft.version,
            "revision": draft.revision,
            "request_version": draft.request_version,
            "mode": draft.mode,
        },
        status_code=201,
    )


@admin_router.get("/knowbot-requests/{request_id}/workdraft/incubations")
async def operator_rounds(
    _: Assigned,
    incubations: Incubations,
    request_id: ItemId,
    before: Annotated[int | None, Query(ge=1)] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> JSONResponse:
    """平台孵化轮次，按轮次倒序分页。"""
    found = await incubations.operator_rounds(
        request_id, before=before, limit=limit + 1
    )
    page = found[:limit]
    gaps = await incubations.gaps_for_rounds(page)
    return _ok(
        {
            "incubations": [incubation_view(r, gaps[r.id]) for r in page],
            "next_before": page[-1].round if len(found) > limit else None,
        }
    )


@admin_router.post("/knowbot-requests/{request_id}/workdraft/incubations")
async def operator_round(
    _: Assigned, body: OperatorRoundIn, incubations: Incubations, request_id: ItemId
) -> JSONResponse:
    """运营发起一轮 AI：在作者的账号、作者上次用的电脑上、用作者的 key 跑，上限是作者
    请平台孵化时设的（decisions ⑯）；建议直接给作者处理。"""
    record = await incubations.operator_start(
        request_id,
        action=body.action,
        instruction=body.instruction,
        step_id=body.step_id,
    )
    return _ok(
        {"incubation": incubation_view(record, await incubations.gaps(record))},
        status_code=201,
    )


@admin_router.post("/knowbot-grants/{grant_id}/decision")
async def decide_platform_test(
    admin: Assigned, body: LightAcceptanceIn, platform: Platform, grant_id: ItemId
) -> JSONResponse:
    """轻受理：接这一次平台测试（进测试栏待发起）或不接（写理由）。"""
    grant = await platform.decide_test(grant_id, body, admin.subject)
    return _ok({"grant": grant_view(grant, platform.now(), admin=True)})


@admin_router.post("/knowbot-requests/{request_id}/hand-back", status_code=204)
async def hand_back(
    admin: Assigned, platform: Platform, request_id: ItemId
) -> Response:
    """平台孵化做完，把草稿交还作者：孵化授权结束，名称转自助。"""
    await platform.hand_back(request_id, admin.subject)
    return Response(status_code=204, headers=NO_STORE)


@admin_router.post("/knowbot-drafts/{draft_id}/review-request", status_code=204)
async def request_review(admin: Assigned, svc: Service, draft_id: ItemId) -> Response:
    """请用户审核这位准专家（web端「审核」里一条待办）。"""
    await svc.operator_draft(draft_id)
    await svc.request_user_review(draft_id, admin.subject)
    return Response(status_code=204, headers=NO_STORE)


@admin_router.get("/knowbot-drafts/{draft_id}/manifest")
async def draft_manifest(
    admin: Assigned, svc: Service, draft_id: ItemId
) -> JSONResponse:
    """这位准专家的清单原文：过程页里只读、可复制（SDD 0037）。"""
    found = await svc.operator_draft(draft_id)
    log.info("knowbot manifest read by=%s draft=%s", admin.subject, found.id)
    return _ok({"draft_id": str(found.id), "manifest": found.manifest})


@admin_router.post("/knowbot-drafts/{draft_id}/rules-review", status_code=204)
async def review_rules(admin: Assigned, svc: Service, draft_id: ItemId) -> Response:
    """逐条核过规则出处（C-L1）；记下是谁核的。"""
    await svc.operator_draft(draft_id)
    await svc.review_rules(draft_id, admin.subject)
    return Response(status_code=204, headers=NO_STORE)


@admin_router.post("/knowbot-drafts/{draft_id}/test")
async def start_test(
    admin: Admin, body: StartTestIn, svc: Service, board: Board, draft_id: ItemId
) -> JSONResponse:
    """拿这位准专家按用例跑一次：新编号。在作者上次自助测试的电脑与目录、用作者的 key
    跑（decisions ⑯），费用上限是作者在授权里设的；作者没有可用的电脑回 409
    author_has_no_computer，没授权（或授权不在了）回 409 not_authorised。"""
    # The key and computer checks can involve remote services. Lock only when
    # creating the run, then verify that this exact claim is still current.
    desk = _desk(board, admin)

    async def current(*, write: bool):
        return await desk.require(
            {"draft_id": draft_id}, write=write, operation="start_test", assignment=None
        )

    try:
        selected = await current(write=False)
    except ValueError:
        raise unavailable() from None

    async def recheck() -> None:
        if (await current(write=True)).event != selected.event:
            raise changed()

    test = await svc.start_test(
        draft_id,
        timeout_seconds=body.timeout_seconds,
        starter=admin.subject,
        recheck_assignment=recheck,
    )
    life = await board.life(str(test.request_id), operator=True)
    return _ok({"test": test_view(test, life, admin=True)}, status_code=201)


@admin_router.post("/knowbot-tests/{test_id}/refresh")
async def refresh(
    _: Assigned, svc: Service, board: Board, test_id: ItemId
) -> JSONResponse:
    await svc.operator_test(test_id)
    test = await svc.refresh(test_id)
    # Finishing a test can end the grant. Only return the action's own result.
    life = await board.life(str(test.request_id))
    return _ok({"test": test_view(test, life, admin=True)})


@admin_router.post("/knowbot-tests/{test_id}/reset", status_code=204)
async def reset(_: Assigned, svc: Service, test_id: ItemId) -> Response:
    """超时还没结论：记平台出错（超时）结束这一次，准专家回到待测。"""
    await svc.operator_test(test_id)
    await svc.reset_stuck(test_id)
    return Response(status_code=204, headers=NO_STORE)


@admin_router.get("/knowbot-tests/{test_id}/outputs")
async def test_outputs(admin: Assigned, svc: Service, test_id: ItemId) -> JSONResponse:
    """这次测试每条用例的成稿与各步交回物：测试人员验证这一稿用（SDD 0037）。"""
    test, request = await svc.operator_test(test_id)
    if test.mode == "rerun":
        # 平台重跑：审核员看结论、不看原始产出（SDD 0046 第五节）
        raise NotFoundError("No such test", code="test_not_found")
    # 产出是用户的分析内容：谁、哪一次、何时读的留一行，不记正文（审读 10-19）
    log.info("knowbot outputs read by=%s test=%s", admin.subject, test.id)
    return _ok(outputs_view(test, await svc.test_outputs(test, request), admin=True))


async def _verify_operator_expert(board: KnowbotBoard, expert_id: str) -> None:
    eid = parse_id(expert_id, "expert")
    expert = await board.repo.get_expert(eid)
    if expert is None:
        raise NotFoundError("No such expert", code="expert_not_found")
    life = await board.life(str(expert.request_id), operator=True)
    if not any(e.id == eid for e in life.experts):
        raise NotFoundError("No such expert", code="expert_not_found")


async def _verify_operator_delivery(board: KnowbotBoard, delivery_id: str) -> None:
    did = parse_id(delivery_id, "delivery")
    delivery = await board.repo.get_delivery(did)
    if delivery is None:
        raise NotFoundError("No such delivery", code="delivery_not_found")
    life = await board.life(str(delivery.request_id), operator=True)
    if not any(d.id == did for d in life.deliveries):
        raise NotFoundError("No such delivery", code="delivery_not_found")


@admin_router.post("/knowbot-experts/{expert_id}/return")
async def return_expert(
    admin: Assigned, experts: Experts, expert_id: ItemId
) -> JSONResponse:
    """交回：把这一版通知用户（用户同意门开始）。"""
    found = await experts.return_to_user(expert_id, admin.subject)
    return _ok({"expert_id": str(found.id), "stage": stage_of(found)})


async def _operator_delivery(board: KnowbotBoard, found: Any) -> dict[str, Any]:
    """回包从运营看的那一份里取：审完了的不带绑定、许可预查、自动查（同列表）。
    撤回、作废后这个名称运营已看不到了的，回只有结论的那一份。"""
    try:
        life = await board.life(str(found.request_id), operator=True)
    except NotFoundError:
        request = await board.repo.get_request(found.request_id)
        assert request is not None
        life = Life(request=request)
    shown = next(
        (d for d in life.deliveries if d.id == found.id),
        replace(found, bindings=[], binding_check=None, auto_check=None),
    )
    return delivery_view(shown, life, admin=True)


@admin_router.get("/knowbot-categories")
async def categories(_: Admin) -> JSONResponse:
    """交付时可选的类目（契约 knowbot-delivery/v1；名称由前端照 knowmart 的叫法写）。"""
    return _ok({"categories": list(CATEGORY_CODES)})


@admin_router.post("/knowbot-deliveries/{delivery_id}/rerun")
async def start_rerun(
    admin: Assigned, deliveries: Deliveries, board: Board, delivery_id: ItemId
) -> JSONResponse:
    """平台发起重跑（公开、自助测的）：在作者的账号下、作者的电脑上、用作者的 key 跑
    （decisions ⑯）。"""
    await _verify_operator_delivery(board, delivery_id)
    test = await deliveries.start_rerun(delivery_id, admin.subject)
    return _ok({"test_id": str(test.id), "status": test.status}, 201)


@admin_router.post("/knowbot-deliveries/{delivery_id}/review")
async def review_delivery(
    admin: Assigned,
    body: DeliveryReviewIn,
    deliveries: Deliveries,
    board: Board,
    delivery_id: ItemId,
) -> JSONResponse:
    """审一次交付：过（公开的选类目）即交 knowmart；不过写理由。交不成记下，可重试。"""
    await _verify_operator_delivery(board, delivery_id)
    found = await deliveries.review(delivery_id, body, admin.subject)
    return _ok(await _operator_delivery(board, found))


class VoidBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=1, max_length=1000)


@admin_router.post("/knowbot-deliveries/{delivery_id}/void")
async def void_delivery(
    admin: Assigned,
    body: VoidBody,
    deliveries: Deliveries,
    board: Board,
    delivery_id: ItemId,
) -> JSONResponse:
    """作废审过了却一直交不成的那一次（写理由）：撤依据，这一版回到「等作者提交」。"""
    await _verify_operator_delivery(board, delivery_id)
    found = await deliveries.void(delivery_id, admin.subject, body.reason)
    return _ok(await _operator_delivery(board, found))


@admin_router.post("/knowbot-deliveries/{delivery_id}/deliver")
async def retry_delivery(
    _: Assigned, deliveries: Deliveries, board: Board, delivery_id: ItemId
) -> JSONResponse:
    """重试交付：审过了、上次交 knowmart 没成功的。"""
    await _verify_operator_delivery(board, delivery_id)
    found = await deliveries.retry(delivery_id)
    return _ok(await _operator_delivery(board, found))


@admin_router.post("/knowbot-experts/{expert_id}/stop")
async def stop_expert(
    admin: Admin, body: StopIn, experts: Experts, board: Board, expert_id: ItemId
) -> JSONResponse:
    """停用上架了的这一版（写理由）；knowmart 那一版跟着停。"""
    await _verify_operator_expert(board, expert_id)
    found = await experts.stop(expert_id, body.reason, admin.subject)
    return _ok({"expert_id": str(found.id), "stage": stage_of(found)})


@admin_router.get("/knowbot-questions")
async def open_questions(
    admin: Admin,
    questions: Questions,
    board: Board,
    target: Annotated[str | None, Query(max_length=96)] = None,
    item_id: UUID | None = None,
) -> JSONResponse:
    """同一岗位的其他代测轮次不随本页取回。"""
    tests = [
        t
        for i in await _desk(board, admin).mine(
            match=lambda i: (
                i.stage == "tests"
                and (item_id is None or item_id == i.id)
                and (target is None or target == i.target())
            )
        )
        for t in i.life.tests
        if target is None or str(t.id) == target
    ]
    if len(tests) != 1:
        return _ok({"questions": []})
    test = tests[0]
    items = [
        (q, d, r)
        for q, d, r in await questions.operator_queue(test.draft_id)
        if (d.id, q.run_id) == (test.draft_id, test.run_id)
    ]
    return _ok({"questions": [question_view(q, d, r, admin=True) for q, d, r in items]})


@admin_router.post("/knowbot-questions/{question_id}/answer")
async def answer_question(
    _: Assigned, body: AnswerBody, questions: Questions, question_id: ItemId
) -> JSONResponse:
    """代测人员只能回答按理由接手的普通问题。"""
    found = await questions.answer_as_operator(question_id, body.given())
    return _ok({"question_id": str(found.id), "sent": found.sent_at is not None})


@admin_router.post("/knowbot-questions/{question_id}/take", status_code=204)
async def question_take(
    _: Assigned, body: TakeBody, questions: Questions, question_id: ItemId
) -> Response:
    """运营写一句理由，把一条归用户的问题改派给自己（只限跑法问题）。"""
    await questions.take(question_id, body.reason)
    return Response(status_code=204, headers=NO_STORE)


@admin_router.post("/knowbot-questions/{question_id}/to-user", status_code=204)
async def question_to_user(
    _: Assigned, questions: Questions, question_id: ItemId
) -> Response:
    await questions.to_user(question_id)
    return Response(status_code=204, headers=NO_STORE)


# ---------- web端：作者独立方法版本；没有管理员代确认入口 ----------
@web_router.get(
    "/knowbot-requests/{request_id}/formal-test-suites/{suite_id}/versions/{version}"
)
async def formal_test_suite(
    principal: User,
    methods: FormalMethods,
    request_id: ItemId,
    suite_id: ItemId,
    version: Annotated[int, Path(ge=1)],
) -> JSONResponse:
    return _ok(
        await methods.test_suite(principal.subject, request_id, suite_id, version)
    )


@web_router.post("/method-units/{method_id}/executions/model-review")
async def review_trial_models(
    principal: User,
    methods: FormalMethods,
    method_id: ItemId,
    body: ReviewFormalModels,
) -> JSONResponse:
    """The studio checks cases and costs for the current author."""
    return _ok(await methods.preview_models(principal.subject, method_id, body))


@web_router.post("/method-units/{method_id}/executions")
async def execute_formal_method(
    principal: User,
    methods: FormalMethods,
    method_id: ItemId,
    body: ExecuteFormalMethod,
) -> JSONResponse:
    return _ok(await methods.execute(principal.subject, method_id, body))


@web_router.get("/knowbot-requests/{request_id}/trial-permissions")
async def trial_permissions(
    principal: User, questions: Questions, request_id: ItemId
) -> JSONResponse:
    """The studio trial tab loads progress for this request, with no prompt details."""
    return _ok(
        {"items": await questions.trial_permissions(principal.subject, request_id)}
    )


@web_router.get("/knowbot-requests/{request_id}/trial-permissions/{question_id}")
async def trial_permission(
    principal: User, questions: Questions, request_id: ItemId, question_id: ItemId
) -> JSONResponse:
    """Reopen this trial or look up its receipt after a lost reply."""
    return _ok(
        (
            await questions.permission(principal.subject, request_id, question_id)
        ).model_dump(mode="json")
    )


@web_router.post("/knowbot-requests/{request_id}/trial-permissions/{question_id}")
async def decide_trial_permission(
    principal: User,
    questions: Questions,
    request_id: ItemId,
    question_id: ItemId,
    body: AuthorPermissionDecision,
) -> JSONResponse:
    """Use the signed-in author for one choice on the original request."""
    return _ok(
        (
            await questions.permission(principal.subject, request_id, question_id, body)
        ).model_dump(mode="json")
    )


@web_router.get("/method-units/{method_id}/executions/{run_id}")
async def formal_execution(
    principal: User,
    methods: FormalMethods,
    method_id: ItemId,
    run_id: ItemId,
    request_id: str,
) -> JSONResponse:
    return _ok(
        await methods.execution(principal.subject, method_id, request_id, run_id)
    )


@web_router.post("/method-units/{method_id}/executions/{run_id}/step-deliveries")
async def receive_trial_branch(
    principal: User,
    methods: FormalMethods,
    method_id: ItemId,
    run_id: ItemId,
    body: ReceiveBranch,
) -> JSONResponse:
    return _ok(
        await methods.receive_trial_branch(principal.subject, method_id, run_id, body)
    )


@web_router.post("/method-units/{method_id}/executions/{run_id}/branch-review")
async def prepare_trial_review(
    principal: User,
    methods: FormalMethods,
    method_id: ItemId,
    run_id: ItemId,
    body: PrepareBranchReview,
) -> JSONResponse:
    return _ok(
        await methods.receive_trial_branch(principal.subject, method_id, run_id, body)
    )


@web_router.post("/method-units/{method_id}/executions/{run_id}/cancel")
async def cancel_formal_execution(
    principal: User,
    methods: FormalMethods,
    method_id: ItemId,
    run_id: ItemId,
    body: CancelFormalExecution,
) -> JSONResponse:
    return _ok(
        await methods.cancel_execution(
            principal.subject, method_id, str(body.request_id), run_id
        )
    )


@web_router.post("/method-units/{method_id}/executions/{run_id}/actions/{call_id}")
async def decide_formal_execution(
    principal: User,
    methods: FormalMethods,
    method_id: ItemId,
    run_id: ItemId,
    call_id: ItemId,
    body: DecideFormalExecution,
) -> JSONResponse:
    return _ok(
        await methods.decide_execution(
            principal.subject, method_id, run_id, call_id, body
        )
    )


@web_router.get("/knowbot-requests/{request_id}/planning-capabilities")
async def planning_capabilities(
    principal: User, methods: FormalMethods, request_id: ItemId
):
    return _ok(await methods.planning_capabilities(principal.subject, request_id))


@web_router.get("/method-directory/browse/{scene}")
async def browse_directory(
    principal: User,
    methods: FormalMethods,
    scene: Literal["owned", "shared"],
    kind: Literal["expert", "tool"],
    category: Annotated[str | None, Query(max_length=64, pattern=r"^[a-z_.]+$")] = None,
    offset: Annotated[int, Query(ge=0, le=2147483647)] = 0,
    request_id: UUID | None = None,
):
    runtime, declaration = await methods._incubation_basis(
        principal.subject, str(request_id) if request_id else None
    )
    body = {"kind": kind, "offset": offset, "category": category}
    if declaration:
        body["question"] = " ".join([declaration["title"], declaration["purpose"]])[
            :2000
        ]
    return _ok(
        await methods.runtimes.browse_directory(runtime, principal.subject, scene, body)
    )


@web_router.get("/slot-vocabulary")
async def slot_vocabulary(_: User) -> JSONResponse:
    from app.domain.knowbots.slot_vocabulary import SLOT_MEANING_CATALOG

    return _ok(
        {
            "vocab_version": "1",
            "domains": [
                {"domain_id": key, "label": domain["label"]}
                for key, domain in SLOT_MEANING_CATALOG.items()
            ],
            "presets": [
                "plain_question",
                "structured_record",
                "data_table",
                "cited_markdown",
                "material_ref",
                "entity_key_list",
            ],
            "archetypes": [
                "S1",
                "S2",
                "S3",
                "S4",
            ],
        }
    )


@web_router.get("/method-drafts")
async def list_method_drafts(
    principal: User,
    drafts: MethodDrafts,
    include_variants: bool = False,
) -> JSONResponse:
    return _ok(
        {
            "items": await drafts.list_drafts(
                principal.subject, include_variants=include_variants
            )
        }
    )


@web_router.post("/method-drafts", status_code=201)
async def create_method_draft(
    principal: User, body: CreateMethodDraftIn, drafts: MethodDrafts
) -> JSONResponse:
    return _ok(await drafts.create(principal.subject, body), status_code=201)


@web_router.get("/method-drafts/{method_id}")
async def get_method_draft(
    principal: User, method_id: ItemId, drafts: MethodDrafts
) -> JSONResponse:
    return _ok(await drafts.get(principal.subject, method_id))


@web_router.delete("/method-drafts/{method_id}", status_code=204)
async def delete_method_draft(
    principal: User,
    method_id: ItemId,
    revision: Annotated[int, Query(ge=0)],
    drafts: MethodDrafts,
) -> Response:
    await drafts.delete(principal.subject, method_id, revision)
    return Response(status_code=204, headers=NO_STORE)


@web_router.patch("/method-drafts/{method_id}")
async def patch_method_draft(
    principal: User,
    method_id: ItemId,
    body: StudioEdit,
    methods: FormalMethods,
) -> JSONResponse:
    return _ok(await methods.edit_from_studio(principal.subject, method_id, body))


@web_router.get("/method-drafts/{method_id}/program-review")
async def program_review(
    principal: User,
    method_id: ItemId,
    revision: Annotated[int, Query(ge=0)],
    methods: FormalMethods,
) -> JSONResponse:
    ctx = await ProgramReviews(methods).author(principal.subject, method_id, revision)
    return _ok({"review": ctx.author_view() if ctx else None})


@web_router.post("/method-drafts/{method_id}/program-review")
async def review_program_proposal(
    principal: User,
    method_id: ItemId,
    body: ReviewChoice | ProgramDecision,
    methods: FormalMethods,
) -> JSONResponse:
    reviews = ProgramReviews(methods)
    if isinstance(body, ProgramDecision):
        return _ok(await reviews.reject(principal.subject, method_id, body))
    return _ok({"review": await reviews.choose(principal.subject, method_id, body)})


@web_router.post("/method-drafts/{method_id}/runtime-anchor")
async def ensure_method_draft_runtime_anchor(
    principal: User, method_id: ItemId, drafts: MethodDrafts
) -> JSONResponse:
    req = await drafts.ensure_runtime_anchor(principal.subject, method_id)
    return _ok({"request_id": str(req.id), "runtime": req.runtime})


@web_router.post("/method-drafts/{method_id}/gaps/spawn", status_code=201)
async def spawn_method_draft_gap_child(
    principal: User,
    method_id: ItemId,
    body: SpawnGapChildIn,
    drafts: MethodDrafts,
) -> JSONResponse:
    return _ok(
        await drafts.spawn_gap_child(principal.subject, method_id, body),
        status_code=201,
    )


@web_router.post("/method-drafts/{method_id}/gaps/bind")
async def bind_method_draft_gap_resolution(
    principal: User,
    method_id: ItemId,
    body: BindGapResolutionIn,
    drafts: MethodDrafts,
) -> JSONResponse:
    return _ok(await drafts.bind_gap_resolution(principal.subject, method_id, body))


@web_router.post("/method-drafts/{method_id}/variants", status_code=201)
async def create_method_variant_draft(
    principal: User,
    method_id: ItemId,
    body: CreateMethodVariantIn,
    drafts: MethodDrafts,
    methods: FormalMethods,
) -> JSONResponse:
    return _ok(
        await drafts.create_variant(
            principal.subject, method_id, body, formal_methods=methods
        ),
        status_code=201,
    )


@web_router.post("/method-drafts/{method_id}/shared-supply")
async def inject_method_draft_shared_supply(
    principal: User,
    method_id: ItemId,
    body: InjectSharedSupplyIn,
    drafts: MethodDrafts,
    methods: FormalMethods,
) -> JSONResponse:
    return _ok(
        await drafts.inject_shared_supply(
            principal.subject, method_id, body, formal_methods=methods
        )
    )


@web_router.get("/method-directory/shared-tools")
async def directory_shared_tools(
    principal: User, methods: FormalMethods, after: UUID | None = None
):
    return _ok(
        await methods.shared_tools(
            principal.subject, None, after=str(after) if after else None
        )
    )


@web_router.get("/method-drafts/{method_id}/specialties")
async def draft_specialties(
    principal: User,
    method_id: ItemId,
    revision: Annotated[int, Query(ge=0)],
    drafts: MethodDrafts,
) -> JSONResponse:
    """Read active vocabulary for the author's program editor and draft selectors."""
    await drafts.page(principal.subject, method_id, revision, None)
    options = await specialty_options()
    if options is None:
        raise ServiceUnavailableError(code="classification_unavailable")
    return _ok(options)


class ToolResourceQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=0, strict=True)
    classification: Filter | None


@web_router.post("/method-drafts/{method_id}/resources")
async def tool_resources(
    principal: User,
    methods: FormalMethods,
    method_id: ItemId,
    body: ToolResourceQuery,
    request: Request,
) -> JSONResponse:
    """Tool step 3 compares sources. A save checks the full catalog."""
    if request.query_params or (
        body.classification and any(g.industry for g in body.classification.choices)
    ):
        raise BadRequestError("Invalid tool filters", code="invalid_specialty")
    return _ok(
        await methods.tool_resources(
            principal.subject, method_id, body.revision, body.classification
        )
    )


@web_router.get("/method-drafts/{method_id}/resources/operations/{reference}")
async def tool_operation(
    principal: User,
    methods: FormalMethods,
    method_id: ItemId,
    reference: Annotated[str, Path(pattern=r"^sha256:[a-f0-9]{64}$")],
    revision: Annotated[int, Query(ge=0)],
) -> JSONResponse:
    """Tool editor previews one reviewed interface without running discovery."""
    return _ok(
        await methods.tool_operation(principal.subject, method_id, revision, reference)
    )


@web_router.get("/method-drafts/{method_id}/resources/programs/{source_id}/{version}")
async def tool_program(
    principal: User,
    methods: FormalMethods,
    method_id: ItemId,
    source_id: UUID,
    version: Annotated[int, Path(ge=1, le=2147483647)],
    revision: Annotated[int, Query(ge=0)],
    digest: Annotated[str, Query(pattern=r"^sha256:[a-f0-9]{64}$")],
    entry: Annotated[str, Query(min_length=1, max_length=200)],
) -> JSONResponse:
    """Preview one version and entry against this author's open tool draft."""
    return _ok(
        await methods.tool_program(
            principal.subject, method_id, revision, source_id, version, digest, entry
        )
    )


@web_router.get(
    "/method-drafts/{method_id}/resources/programs/{source_id}/{version}/samples"
)
async def program_samples(
    principal: User,
    methods: FormalMethods,
    method_id: ItemId,
    source_id: UUID,
    version: Annotated[int, Path(ge=1, le=2147483647)],
    revision: Annotated[int, Query(ge=0)],
    digest: Annotated[str, Query(pattern=r"^sha256:[a-f0-9]{64}$")],
    older_baseline: UUID | None = None,
    older_candidate: UUID | None = None,
):
    """Tool step ③ compares existing center trials before adopting an upgrade."""
    from app.application.services.program_checks import review_samples

    return _ok(
        await review_samples(
            methods,
            principal.subject,
            method_id,
            revision,
            source_id,
            version,
            digest,
            older_baseline,
            older_candidate,
        )
    )


class IncubationAssetSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    asset_id: UUID
    revision: int = Field(strict=True, ge=1)
    digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")


@web_router.put(
    "/knowbot-requests/{request_id}/incubation-tools/{method_id}/versions/{version}/installation"
)
async def select_incubation_binding(
    principal: User,
    methods: FormalMethods,
    request_id: ItemId,
    method_id: UUID,
    version: Annotated[int, Path(ge=1)],
    body: IncubationAssetSelection,
):
    from app.domain.knowbots.formal_method import MethodRef

    return _ok(
        await methods.select_incubation_binding(
            principal.subject,
            request_id,
            MethodRef(method_id=method_id, version=version, digest=body.digest),
            body.asset_id,
            body.revision,
        )
    )


@web_router.get("/knowbot-requests/{request_id}/incubation-tools")
async def shared_incubation_tools(
    principal: User,
    methods: FormalMethods,
    request_id: ItemId,
    after: UUID | None = None,
):
    return _ok(
        await methods.shared_tools(
            principal.subject, request_id, after=str(after) if after else None
        )
    )


@web_router.get("/method-drafts/{method_id}/program-checks")
async def program_checks(
    principal: User,
    methods: FormalMethods,
    method_id: ItemId,
    revision: Annotated[int, Query(ge=1)],
    after: UUID | None = None,
):
    """Studio step ④ reviews existing program evidence without resubmitting a test."""
    from app.application.services.program_checks import review_program_checks

    return _ok(
        await review_program_checks(
            methods, principal.subject, method_id, revision, after
        )
    )


@web_router.post("/method-units/{method_id}/validations")
async def validate_formal_method(
    principal: User,
    methods: FormalMethods,
    method_id: ItemId,
    body: ValidateFormalMethod,
) -> JSONResponse:
    return _ok(await methods.validate(principal.subject, method_id, body))


@web_router.get("/method-units/{method_id}/validations/{run_id}")
async def formal_validation(
    principal: User,
    methods: FormalMethods,
    method_id: ItemId,
    run_id: ItemId,
    request_id: str,
) -> JSONResponse:
    return _ok(
        await methods.validation(principal.subject, method_id, request_id, run_id)
    )


@web_router.put("/method-units/{method_id}/formal-versions/{version}")
async def freeze_formal_version(
    principal: User,
    methods: FormalMethods,
    method_id: ItemId,
    version: Annotated[int, Path(ge=1, le=999999)],
    body: FreezeFormalMethod,
) -> JSONResponse:
    return _ok(
        method_version_view(
            await methods.freeze(principal.subject, method_id, version, body)
        )
    )


class FormalListingConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")


@web_router.put("/method-units/{method_id}/formal-versions/{version}/self-listing")
async def confirm_formal_self_listing(
    principal: User,
    methods: FormalMethods,
    method_id: UUID,
    version: Annotated[int, Path(ge=1, le=999999)],
    body: FormalListingConfirmation,
):
    from app.domain.knowbots.formal_method import MethodRef

    return _ok(
        await methods.list_for_self(
            principal.subject,
            MethodRef(method_id=method_id, version=version, digest=body.digest),
        )
    )


@web_router.get("/method-units/{method_id}/formal-versions/{version}")
async def formal_version(
    principal: User,
    methods: FormalMethods,
    method_id: ItemId,
    version: Annotated[int, Path(ge=1, le=999999)],
) -> JSONResponse:
    return _ok(
        method_version_view(await methods.get(principal.subject, method_id, version))
    )


@web_router.get("/method-units/{method_id}/formal-versions/{version}/classification")
async def version_classification(
    principal: User,
    methods: FormalMethods,
    method_id: ItemId,
    version: Annotated[int, Path(ge=1, le=999999)],
    operation: UUID | None = None,
) -> JSONResponse:
    """作者从已持有版本详情查目录归属，或按原操作号查回。"""
    record = await methods.get(principal.subject, method_id, version)
    return _ok(await classification(record, operation=operation))


@web_router.post("/method-units/{method_id}/formal-versions/{version}/classification")
async def edit_version_classification(
    principal: User,
    methods: FormalMethods,
    method_id: ItemId,
    version: Annotated[int, Path(ge=1, le=999999)],
    change: ClassifyVersion,
) -> JSONResponse:
    """只授权作者维护该版的目录描述，不触发开稿或冻结。"""
    record = await methods.get(principal.subject, method_id, version)
    return _ok(await classification(record, change=change))


@web_router.get("/method-units/{method_id}/formal-versions/{version}/working-copy")
async def review_working_copy(
    principal: User,
    methods: FormalMethods,
    method_id: UUID,
    version: Annotated[int, Path(ge=1, le=999999)],
) -> JSONResponse:
    """Studio checks the selected frozen version and any outstanding edits."""
    return _ok(await working_copy(methods, principal.subject, method_id, version))


@web_router.put("/method-units/{method_id}/formal-versions/{version}/working-copy")
async def start_working_copy(
    principal: User,
    methods: FormalMethods,
    method_id: UUID,
    version: Annotated[int, Path(ge=1, le=999999)],
    body: CopyBasis,
) -> JSONResponse:
    """Studio asks to start a revision only after the author's explicit choice."""
    return _ok(await working_copy(methods, principal.subject, method_id, version, body))


@web_router.get("/method-units/{method_id}/variants")
async def list_method_variants(
    principal: User,
    drafts: MethodDrafts,
    method_id: ItemId,
    version: Annotated[int | None, Query(ge=1, le=999999)] = None,
) -> JSONResponse:
    return _ok(
        await drafts.list_variants(principal.subject, method_id, version=version)
    )


@web_router.post("/method-units/{method_id}/formal-versions/{version}/rebind-variants")
async def rebind_method_variants(
    principal: User,
    drafts: MethodDrafts,
    methods: FormalMethods,
    method_id: ItemId,
    version: Annotated[int, Path(ge=1, le=999999)],
    body: RebindVariantsIn,
) -> JSONResponse:
    return _ok(
        await drafts.rebind_variants(
            principal.subject, method_id, version, body, formal_methods=methods
        )
    )


@web_router.get("/method-units")
async def my_methods(
    principal: User,
    methods: FormalMethods,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    request_id: UUID | None = None,
) -> JSONResponse:
    return _ok(
        {
            "items": await methods.listing(
                principal.subject,
                limit=limit,
                offset=offset,
                request_id=str(request_id) if request_id else None,
            )
        }
    )


@admin_router.get("/knowbot-manual-releases")
async def manual_release_queue(_: Admin, service: ManualReleases) -> JSONResponse:
    # Only the author-opted-in package is exposed; no other private drafts/data.
    return _ok(
        {"items": [release_view(r) for r in await service.repo.list_manual_releases()]}
    )


@admin_router.get("/knowbot-manual-releases/{release_id}")
async def manual_release_detail(
    _: Admin, service: ManualReleases, release_id: ItemId
) -> JSONResponse:
    found = await service.repo.get_manual_release(parse_id(release_id))
    if found is None:
        raise NotFoundError("No release request", code="manual_release_not_found")
    draft = await service.repo.get_draft(found.draft_id)
    return _ok(
        {
            "request": release_view(found),
            "manifest": None if draft is None else draft.manifest,
        }
    )


@admin_router.post("/knowbot-manual-releases/{release_id}/decision")
async def decide_manual_release(
    admin: Admin,
    service: ManualReleases,
    release_id: ItemId,
    body: ManualReleaseDecision,
) -> JSONResponse:
    return _ok(
        release_view(
            await service.decide(str(parse_id(release_id)), admin.subject, body)
        )
    )


@web_router.get("/authorizations/{grant_id}")
async def authorization_impact(
    principal: User, platform: Platform, grant_id: UUID, response: Response
) -> GrantImpact:
    response.headers.update(NO_STORE)
    return await platform.impact(principal.subject, grant_id)


@web_router.post("/authorizations/{grant_id}/withdraw")
async def withdraw_authorization(
    principal: User,
    platform: Platform,
    grant_id: UUID,
    body: GrantWithdrawal,
    response: Response,
) -> GrantImpact:
    response.headers.update(NO_STORE)
    return await platform.withdraw(principal.subject, grant_id, body)
