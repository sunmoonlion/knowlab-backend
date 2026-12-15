"""One staff assignment covers one author grant, stage and source revision."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field

from app.application.errors.exceptions import (
    ConcurrencyConflictError,
    ForbiddenError,
    NotFoundError,
)
from app.application.ports.knowbots import AssignmentEvent
from app.application.services.knowbot_board import KnowbotBoard, Life
from app.application.services.knowbot_experts import stage_of
from app.application.services.knowbot_grants import reviewing
from app.domain.knowbots.lifecycle import ACTIVE_TESTS, review_state
from app.domain.security import Principal
from app.domain.security.staff_policy import PAGES, VERSION


class AssignmentChange(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    operation_id: UUID
    item_id: UUID
    revision: int = Field(strict=True, ge=0)
    action: Literal["claim", "release", "recall"]
    reason: str = Field(default="", max_length=300)


def unavailable() -> NotFoundError:
    return NotFoundError("Assignment unavailable", code="assignment_unavailable")


def changed() -> ConcurrencyConflictError:
    return ConcurrencyConflictError("Reload the queue", code="assignment_changed")


@dataclass(frozen=True)
class Item:
    stage: str
    kind: str
    basis: UUID
    version: int
    life: Life
    deadline: datetime | None = None
    event: AssignmentEvent | None = None

    @property
    def id(self) -> UUID:
        # Renewal must not restore a previous assignment.
        until = self.deadline.astimezone(UTC).isoformat() if self.deadline else ""
        return uuid5(self.basis, f"{self.stage}/{self.kind}/{self.version}/{until}")

    def assigned(self, now: datetime) -> bool:
        e = self.event
        return bool(
            e
            and e.action == "claim"
            and e.expires_at > now
            and e.policy_version == VERSION
        )

    def mine(self, actor: Principal, now: datetime) -> bool:
        e = self.event
        return bool(
            self.assigned(now)
            and e
            and e.actor_id == actor.actor_id
            and e.job == actor.roles[0]
            and e.actor_epoch == actor.session_epoch
        )

    def target(self) -> str:
        """Resolve the selected item only after confirming the current assignee."""
        if self.stage == "acceptance":
            if self.kind == "test":
                return f"light:{self.basis}"
            return f"{self.life.request.id}:{self.version}"
        if self.stage == "incubation":
            if self.life.needs_incubation():
                return f"todo:{self.life.request.id}"
            return str(self.life.drafts[-1].id)
        if self.stage == "tests":
            if self.life.tests:
                return str(self.life.tests[-1].id)
            return f"draft:{self.life.drafts[0].id}"
        if self.kind == "rules":
            return str(self.life.drafts[0].id)
        return str(self.life.experts[0].id)

    def summary(self, now: datetime) -> dict:
        return {
            "item_id": str(self.id),
            "request_id": str(self.life.request.id),
            "stage": self.stage,
            "kind": self.kind,
            "source_revision": self.version,
            "revision": self.event.revision if self.event else 0,
            "assigned": self.assigned(now),
            "deadline": self.deadline.isoformat() if self.deadline else None,
        }


def current_items(life: Life, now: datetime) -> list[Item]:
    """Build disjoint views. Historical runs and unrelated grants confer no rights."""
    req = life.request
    result: list[Item] = []
    blank = Life(request=replace(req, origin=None, case_answers={}))
    for grant in life.grants:
        if (
            grant.status not in ("pending", "active")
            or grant.granted_by != req.owner_subject
            or grant.ended_at is not None
            or (grant.expires_at is not None and grant.expires_at <= now)
            or (grant.status == "active" and grant.expires_at is None)
        ):
            continue
        if grant.kind == "incubate" and req.incubation_mode == "platform":
            version = req.latest_version
            versions = tuple(v for v in life.versions if v.version == version)
            if not versions:
                continue
            view = replace(blank, grants=(grant,), versions=versions)
            decision = life.acceptances.get(version)
            if not decision or decision.kind == "self":
                result.append(
                    Item(
                        "acceptance",
                        "incubate",
                        grant.id,
                        version,
                        view,
                        grant.expires_at,
                    )
                )
            elif decision.accepted and grant.status == "active":
                drafts = tuple(
                    d
                    for d in life.drafts
                    if d.mode == "platform" and d.request_version == version
                )
                view = replace(view, drafts=drafts, acceptances={version: decision})
                result.append(
                    Item(
                        "incubation",
                        "incubate",
                        grant.id,
                        version,
                        view,
                        grant.expires_at,
                    )
                )
        elif grant.kind == "test" and grant.draft_id:
            draft = life.draft(grant.draft_id)
            if not draft or draft.status not in ("pending_test", "testing"):
                continue
            if review_state(draft.user_review) in ("pending", "not_ok") or (
                draft.version in life.expert_versions()
            ):
                continue
            if (
                grant.status == "active"
                and draft.status == "pending_test"
                and not draft.rules_reviewed_by
            ):
                result.append(
                    Item(
                        "delivery",
                        "rules",
                        grant.id,
                        draft.revision,
                        replace(blank, drafts=(replace(draft, user_review=None),)),
                        grant.expires_at,
                    )
                )
            # Testing access conveys neither implementation nor private work history.
            draft = replace(draft, user_review=None)
            view = replace(blank, drafts=(draft,), grants=(grant,))
            if grant.status == "pending" and draft.status == "pending_test":
                result.append(
                    Item(
                        "acceptance",
                        "test",
                        grant.id,
                        draft.revision,
                        view,
                        grant.expires_at,
                    )
                )
            elif grant.status == "active":
                tests = tuple(
                    t
                    for t in life.tests
                    if t.draft_id == draft.id
                    and t.mode == "platform"
                    and t.started_at >= grant.granted_at
                    and t.status in ACTIVE_TESTS
                )
                if draft.status == "testing" and not tests:
                    continue
                result.append(
                    Item(
                        "tests",
                        "test",
                        grant.id,
                        draft.revision,
                        replace(view, tests=tests),
                        grant.expires_at,
                    )
                )

    for expert in life.experts:
        delivery = life.open_delivery(expert.id)
        if delivery and reviewing(delivery):
            kind, basis = "review", delivery.id
        elif delivery and delivery.status == "approved":
            kind, basis = "retry", delivery.id
            delivery = replace(
                delivery, bindings=[], binding_check=None, auto_check=None
            )
        elif stage_of(expert) == "to_return" and expert.needs_return:
            kind, basis = "return", expert.id
        else:
            continue
        # Only the handback or submitted package, never the author's test files.
        test = life.test(expert.test_id)
        view = replace(
            blank,
            experts=(expert,),
            deliveries=(delivery,) if delivery else (),
            tests=(replace(test, report=None, evidence=None),) if test else (),
        )
        result.append(Item("delivery", kind, basis, expert.version, view))
    return result


class LabDesk:
    def __init__(
        self,
        board: KnowbotBoard,
        actor: Principal,
        can_review: Callable[[UUID], bool] | None = None,
    ):
        if (
            actor.app != "knowlab"
            or actor.surface != "admin"
            or not actor.actor_id
            or len(actor.roles) != 1
            or actor.expires_at <= board.now()
        ):
            raise ForbiddenError("No active staff identity")
        self.can_review = can_review
        self.board = board
        self.actor = actor
        self.repo = board.repo
        self.job = actor.roles[0]
        self.manager = self.job == "knowlab.manager"

    async def items(
        self, request_id: UUID | None = None, *, assigned_only: bool = False
    ) -> list[Item]:
        lives = (
            await self.board.staff_lives(
                self.job, self.actor.actor_id if assigned_only else None
            )
            if request_id is None
            else [await self.board.life(str(request_id))]
        )
        events = {
            e.item_id: e
            for e in await self.repo.latest_assignments(
                [life.request.id for life in lives]
            )
        }
        now = self.board.now()
        items = []
        for life in lives:
            if not self.manager and self.actor.subject == life.request.owner_subject:
                continue
            for item in current_items(life, now):
                if (
                    not self.manager
                    and item.kind == "review"
                    and (not self.can_review or not self.can_review(item.basis))
                ):
                    continue
                if self.manager or self.job in PAGES[item.stage]:
                    items.append(replace(item, event=events.get(item.id)))
        items.sort(
            key=lambda i: (i.deadline is None, i.deadline, i.life.request.id, i.id)
        )
        return items

    async def mine(self, request_id: UUID | None = None) -> list[Item]:
        items = await self.items(request_id, assigned_only=True)
        now = self.board.now()
        return [i for i in items if i.mine(self.actor, now)]

    async def change(self, request_id: UUID, body: AssignmentChange) -> AssignmentEvent:
        actor = self.actor
        if self.manager != (body.action == "recall") or actor.actor_id is None:
            raise ForbiddenError("Wrong job for assignment change")
        if body.action != "claim" and not body.reason:
            raise ConcurrencyConflictError("Give a reason", code="reason_required")
        async with self.repo.transaction():
            await self.repo.lock_request(request_id)
            previous = await self.repo.assignment_receipt(body.operation_id)
            if previous:
                if (
                    previous.request_id,
                    previous.item_id,
                    previous.action,
                    previous.actor_id,
                    previous.actor_epoch,
                    previous.job,
                    previous.revision,
                    previous.reason,
                ) != (
                    request_id,
                    body.item_id,
                    body.action,
                    actor.actor_id,
                    actor.session_epoch,
                    self.job,
                    body.revision + 1,
                    body.reason,
                ):
                    raise changed()
                return previous
            item = next(
                (i for i in await self.items(request_id) if i.id == body.item_id), None
            )
            if not item:
                raise unavailable()
            now = self.board.now()
            if body.revision != (item.event.revision if item.event else 0):
                raise changed()
            if body.action == "claim":
                if item.assigned(now) or actor.expires_at <= now:
                    raise changed()
            elif not item.assigned(now) or (
                not self.manager and not item.mine(actor, now)
            ):
                raise unavailable()
            event = AssignmentEvent(
                operation_id=body.operation_id,
                request_id=request_id,
                item_id=item.id,
                stage=item.stage,
                basis_id=item.basis,
                source_revision=item.version,
                revision=body.revision + 1,
                action=body.action,
                actor_id=actor.actor_id,
                actor_epoch=actor.session_epoch,
                job=self.job,
                policy_version=VERSION,
                reason=body.reason,
                occurred_at=now,
                expires_at=actor.expires_at,
            )
            await self.repo.record_assignment(event)
            return event

    async def require(
        self, params: dict, *, write: bool, operation: str, assignment: str | None
    ) -> Item:
        """Resolve the actual parent; a caller cannot choose a different grant."""
        draft_id = test_id = delivery_id = expert_id = grant_id = run_id = None
        if "request_id" in params:
            request_id = UUID(params["request_id"])
        elif "grant_id" in params:
            grant_id = UUID(params["grant_id"])
            grant = await self.repo.get_grant(grant_id)
            if not grant:
                raise unavailable()
            request_id = grant.request_id
        elif "test_id" in params:
            test_id = UUID(params["test_id"])
            test = await self.repo.get_test(test_id)
            if not test:
                raise unavailable()
            request_id = test.request_id
        elif "delivery_id" in params:
            delivery_id = UUID(params["delivery_id"])
            delivery = await self.repo.get_delivery(delivery_id)
            if not delivery:
                raise unavailable()
            request_id = delivery.request_id
        elif "expert_id" in params:
            expert_id = UUID(params["expert_id"])
            expert = await self.repo.get_expert(expert_id)
            if not expert:
                raise unavailable()
            request_id = expert.request_id
        else:
            if "question_id" in params:
                question = await self.repo.get_question(UUID(params["question_id"]))
                if not question or not question.draft_id:
                    raise unavailable()
                draft_id, run_id = question.draft_id, question.run_id
            elif "draft_id" in params:
                draft_id = UUID(params["draft_id"])
            else:
                raise unavailable()
            draft = await self.repo.get_draft(draft_id)
            if not draft:
                raise unavailable()
            request_id = draft.request_id

        if write:
            await self.repo.lock_request(request_id)
        for item in await self.mine(request_id):
            view = item.life
            if operation == "accept":
                eligible = (
                    item.stage == "acceptance"
                    and item.kind == "incubate"
                    and str(item.version) == params["version"]
                )
            elif grant_id:
                eligible = item.stage == "acceptance" and item.basis == grant_id
            elif delivery_id:
                eligible = item.stage == "delivery" and item.basis == delivery_id
            elif expert_id:
                eligible = item.kind == "return" and item.basis == expert_id
            elif test_id:
                eligible = item.stage == "tests" and view.test(test_id) is not None
            elif run_id:
                eligible = item.stage == "tests" and any(
                    t.run_id == run_id and t.draft_id == draft_id for t in view.tests
                )
            elif draft_id and operation == "review_rules":
                eligible = item.kind == "rules" and view.draft(draft_id) is not None
            elif draft_id:
                stage = "tests" if operation == "start_test" else "incubation"
                eligible = item.stage == stage and view.draft(draft_id) is not None
            else:
                eligible = item.stage == "incubation"
            if eligible:
                if item.stage == "acceptance" and (
                    not item.event or str(item.event.operation_id) != assignment
                ):
                    raise changed()
                return item
        raise unavailable()
