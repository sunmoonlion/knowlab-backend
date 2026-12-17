"""Verify cross-account conflicts before releasing private application data."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from app.application.dto.relationship import ConflictReceipt
from app.application.errors.exceptions import ServiceUnavailableError
from app.domain.knowbots.drafts import KnowbotRequestIn
from app.infrastructure.external import lab_relationship
from app.interfaces.endpoints import knowbot_routes
from tests.knowbot_fakes import OWNER, request_body
from tests.test_knowbot_creation_routes import (
    ADMIN,
    ADMIN_SID,
    ALL_CLEAR,
    QUEUE,
    claim,
    client,
)
from tests.test_knowbot_creation_routes import wired as wired


def receipt(**updates):
    return ConflictReceipt.model_validate(
        dict(
            recheck=None,
            check_id=uuid4(),
            result="different",
            revision=14,
            checked_at=datetime.now(UTC),
        )
        | updates
    )


async def test_relationship_changes_invalidate_material_count_and_decision(
    wired, monkeypatch
):
    svc, repo, runtime, _ = wired
    req = await svc.submit(OWNER, KnowbotRequestIn.model_validate(request_body()))
    detail = f"/api/admin/v1/knowbot-requests/{req.id}"
    decision = detail + "/versions/1/acceptance"
    available = QUEUE + "?view=available"
    log = []
    proof = receipt()

    async def compare(check):
        log.append(check)
        assert check.candidate.subject == "operator"
        assert check.reporter.subject == OWNER
        assert check.reporter.organization == "customers"
        return proof

    monkeypatch.setattr(knowbot_routes, "check_lab_relationship", compare)
    async with client() as c:
        c.cookies.set(ADMIN_SID, "incubation")
        row, body = await claim(c, "acceptance")
        assert [q.action for q in log] == ["queue", "claim"]
        assert log[-1].issue == UUID(row["item_id"])
        [event] = repo.assignments.values()
        assert event.check_id == proof.check_id and event.pair_revision == 14
        assert (await c.get(detail)).status_code == 200
        for result in ["unknown", "same", "different"]:
            proof = receipt(result=result, revision=15)
            assert (await c.get(detail)).status_code == 404
            assert not (await c.get(QUEUE)).json()["items"]
            assert not (await c.get("/api/admin/v1/knowbot-board/acceptance")).json()[
                "items"
            ]
            assert (await c.get("/api/admin/v1/knowbot-counts")).json()["counts"][
                "acceptance"
            ] == 0
            response = await c.post(decision, json=ALL_CLEAR, headers=ADMIN)
            assert response.status_code == 404 and log[-1].action == "decision"
            assert not repo.acceptances and not repo.tests and not runtime.started
        path = QUEUE + "/" + str(req.id)
        assert (await c.post(path, json=body, headers=ADMIN)).json()["revision"] == 1
        assert (await c.get(detail)).status_code == 404
        # A supervisor may recall a stale assignment, without seeing the author.
        c.cookies.set(ADMIN_SID, "manager")
        [summary] = (await c.get(QUEUE + "?view=supervise")).json()["items"]
        assert summary.keys() == row.keys()
        recall = body | dict(
            operation_id=str(uuid4()),
            revision=1,
            action="recall",
            reason="verification changed",
        )
        assert (await c.post(path, json=recall, headers=ADMIN)).status_code == 200
        c.cookies.set(ADMIN_SID, "incubation")
        for result in ["unknown", "same"]:
            proof = receipt(result=result, revision=16)
            pending = (await c.get(available)).json()
            assert pending["items"] == []
            assert pending["verification_pending"] == (result == "unknown")
            altered = body | dict(revision=2, operation_id=str(uuid4()))
            assert (await c.post(path, json=altered, headers=ADMIN)).status_code == 404
        proof = receipt(revision=17)
        await claim(c, "acceptance")
        assert (await c.get(detail)).status_code == 200
        assert len(repo.assignments) == 3 and not repo.acceptances


async def test_no_staff_or_author_binding_and_change_while_verifying(
    wired, monkeypatch
):
    svc, repo, *_ = wired
    req = await svc.submit(OWNER, KnowbotRequestIn.model_validate(request_body()))
    current = None
    trace = []

    async def binding(handler, owner, *, lock):
        assert owner == OWNER
        if lock:
            trace.append("author lock")
        return current

    async def compare(check):
        nonlocal current
        trace.append(check.action)
        if check.action == "claim":
            current = ("customers", 2)
        return receipt()

    async def lock(rid):
        assert rid == req.id
        trace.append("request lock")

    monkeypatch.setattr(repo, "lock_request", lock)
    monkeypatch.setattr(repo, "author_binding", binding)
    monkeypatch.setattr(knowbot_routes, "check_lab_relationship", compare)
    async with client() as c:
        c.cookies.set(ADMIN_SID, "incubation")
        queue = QUEUE + "?view=available"
        assert (await c.get(queue)).json()["verification_pending"]
        assert not trace
        current = ("customers", 1)
        [row] = (await c.get(queue)).json()["items"]
        body = dict(
            item_id=row["item_id"],
            operation_id=str(uuid4()),
            action="claim",
            revision=0,
        )
        response = await c.post(QUEUE + "/" + str(req.id), json=body, headers=ADMIN)
        assert response.status_code == 409
        assert not repo.assignments
        assert (
            trace[:3] == ["queue", "claim", "request lock"]
            and trace[-1] == "author lock"
        )


@pytest.mark.parametrize(
    "fault", ["old", "future", "zero", "outage", "malformed", "wrong-status"]
)
async def test_bad_or_stale_result_is_never_a_clearance(wired, monkeypatch, fault):
    svc, repo, *_ = wired
    await svc.submit(OWNER, KnowbotRequestIn.model_validate(request_body()))

    class CheckTransport:
        async def request(self, method, path, *, json):
            assert method == "POST" and path == "/api/internal/v1/accounts/lab-conflict"
            assert set(json) == {
                "source",
                "revision",
                "action",
                "candidate",
                "reporter",
                "issue",
            }
            assert json["source"] == "knowlab"
            if fault == "outage":
                raise ServiceUnavailableError()
            data = receipt().model_dump(mode="json")
            if fault in ("old", "future"):
                dt = datetime.now(UTC) + timedelta(
                    seconds=-35 if fault == "old" else 10
                )
                data["checked_at"] = dt.isoformat()
            elif fault == "zero":
                data["revision"] = 0
            elif fault == "malformed":
                del data["check_id"]
            return 201 if fault == "wrong-status" else 200, data

    monkeypatch.setattr(lab_relationship, "_client", CheckTransport)
    monkeypatch.setattr(
        knowbot_routes,
        "check_lab_relationship",
        lab_relationship.check_lab_relationship,
    )
    async with client() as c:
        c.cookies.set(ADMIN_SID, "incubation")
        result = await c.get(QUEUE + "?view=available")
        assert (
            result.status_code == 503
            and result.json()["code"] == "conflict_unavailable"
        )
        assert not repo.assignments and not repo.acceptances
