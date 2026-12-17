"""D02. An application identifier never grants access to the author or a test."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from app.application.errors.exceptions import ConcurrencyConflictError
from app.application.services.knowbot_platform import KnowbotPlatformService
from app.domain.knowbots.drafts import KnowbotRequestIn
from app.domain.knowbots.platform_grants import PlatformTestIn
from tests.grant_support import revoke
from tests.knowbot_fakes import (
    OWNER,
    accepted_request,
    authorize_test,
    manifest,
    platform_draft,
    request_body,
)
from tests.test_knowbot_creation_routes import (
    ADMIN,
    ADMIN_SID,
    ALL_CLEAR,
    QUEUE,
    claim,
    client,
)
from tests.test_knowbot_creation_routes import wired as wired


async def test_claim_recall_and_old_decision(wired):
    svc, repo, runtime, _ = wired
    req = await svc.submit(OWNER, KnowbotRequestIn.model_validate(request_body()))
    detail = f"/api/admin/v1/knowbot-requests/{req.id}"
    decide = detail + "/versions/1/acceptance"
    queue = QUEUE + "/" + str(req.id)
    board = "/api/admin/v1/knowbot-board/acceptance"

    async with client() as c:
        c.cookies.set(ADMIN_SID, "incubation")
        assert (await c.get(board)).json()["items"] == []
        assert (await c.get(detail)).status_code == 404
        assert (await c.post(decide, headers=ADMIN, json=ALL_CLEAR)).status_code == 404
        assert not repo.assignments
        row, body = await claim(c, "acceptance")
        assert set(row) == {
            "request_id",
            "item_id",
            "stage",
            "kind",
            "source_revision",
            "revision",
            "assigned",
            "deadline",
        }
        assert (await c.get(detail)).json()["versions"][0]["idea"] == req.idea
        [shown] = (await c.get(board)).json()["items"]
        assert shown["assignment"] == body["operation_id"]
        same = await c.post(queue, headers=ADMIN, json=body)
        assert same.json()["revision"] == 1
        conflict = await c.post(queue, headers=ADMIN, json=body | {"reason": "other"})
        assert conflict.status_code == 409 and len(repo.assignments) == 1

        for login in ("other", "testing", "manager"):
            c.cookies.set(ADMIN_SID, login)
            assert (await c.get(detail)).status_code == (
                403 if login == "manager" else 404
            )
            assert (
                not (await c.get("/api/admin/v1/knowbot-counts"))
                .json()["counts"]
                .get("acceptance", 0)
            )
        [summary] = (await c.get(QUEUE + "?view=supervise")).json()["items"]
        assert summary["assigned"] and summary.keys() == row.keys()
        recall = body | dict(
            operation_id=str(uuid4()),
            revision=1,
            action="recall",
            reason="end of shift",
        )
        assert (await c.post(queue, headers=ADMIN, json=recall)).status_code == 200
        c.cookies.set(ADMIN_SID, "incubation")
        assert (await c.get(detail)).status_code == 404
        assert (await c.post(queue, headers=ADMIN, json=body)).json()["revision"] == 1
        assert (await c.get(detail)).status_code == 404
        await claim(c, "acceptance")
        old = ADMIN | {"X-Lab-Assignment": body["operation_id"]}
        assert (await c.post(decide, headers=old, json=ALL_CLEAR)).status_code == 409
        await revoke(KnowbotPlatformService(repo), OWNER, str(req.id))
        assert (await c.get(detail)).status_code == 404
        assert (await c.get(board)).json()["items"] == []
        assert (await c.post(decide, headers=ADMIN, json=ALL_CLEAR)).status_code == 404
        assert repo.acceptances[(req.id, 1)].kind == "self"
        assert len(repo.assignments) == 3
        assert not runtime.started and not repo.tests


async def test_only_incubation_grant_cannot_pay_for_a_test(wired):
    svc, repo, runtime, _ = wired
    req = await accepted_request(svc, budget_limit="7.00")
    draft = await platform_draft(svc, str(req.id), manifest())
    await svc.review_rules(str(draft.id), "reviewer")
    with pytest.raises(ConcurrencyConflictError, match="Test authorization"):
        await svc.platform_budget(draft)
    with pytest.raises(ConcurrencyConflictError) as exc:
        await svc.start_test(str(draft.id), timeout_seconds=600)
    assert exc.value.code == "not_authorised"
    assert not runtime.started and not repo.tests
    grant = await authorize_test(svc, draft, "8.50")
    assert await svc.platform_budget(draft) == "8.50"
    async with client() as c:
        c.cookies.set(ADMIN_SID, "testing")
        await claim(c, "tests")
        detail = f"/api/admin/v1/knowbot-requests/{req.id}"
        shown = (await c.get(detail)).json()
        assert not shown["versions"] and not shown["drafts"][0]["rule_sources"]
        assert [row["grant_id"] for row in shown["grants"]] == [str(grant.id)]
        assert "solves" not in str(shown)
        assert (await c.get(detail + "/workdraft")).status_code == 403
        repo.grants[grant.id] = replace(grant, expires_at=datetime.now(UTC))
        assert (await c.get(detail)).status_code == 404
        assert (await c.get("/api/admin/v1/knowbot-counts")).json()["counts"] == {
            "tests": 0
        }
        start = f"/api/admin/v1/knowbot-drafts/{draft.id}/test"
        assert (
            await c.post(start, headers=ADMIN, json={"timeout_seconds": 600})
        ).status_code == 404
        assert not runtime.started and not repo.tests


async def test_expired_pending_and_receipt_failure(wired, monkeypatch):
    svc, repo, *_ = wired
    req = await accepted_request(svc)
    draft = await platform_draft(svc, str(req.id), manifest())
    platform = KnowbotPlatformService(repo)
    grant = await platform.ask_platform_test(
        OWNER, str(draft.id), PlatformTestIn(agree=True, budget_limit=Decimal("2"))
    )
    async with client() as c:
        c.cookies.set(ADMIN_SID, "incubation")
        [row] = (await c.get(QUEUE + "?view=available&column=acceptance")).json()[
            "items"
        ]
        body = dict(
            operation_id=str(uuid4()),
            item_id=row["item_id"],
            revision=0,
            action="claim",
        )
        save = repo.record_assignment

        async def fail(event):
            await save(event)
            raise RuntimeError("storage unavailable")

        monkeypatch.setattr(repo, "record_assignment", fail)
        with pytest.raises(RuntimeError, match="storage unavailable"):
            await c.post(QUEUE + "/" + str(req.id), json=body, headers=ADMIN)
        assert not repo.assignments
        monkeypatch.setattr(repo, "record_assignment", save)
        repo.grants[grant.id] = replace(
            grant, expires_at=datetime.now(UTC) - timedelta(seconds=1)
        )
        assert not (await c.get(QUEUE + "?view=available&column=acceptance")).json()[
            "items"
        ]
        denied = await c.post(QUEUE + "/" + str(req.id), json=body, headers=ADMIN)
        assert denied.status_code == 404 and not repo.assignments
        assert repo.grants[grant.id].status == "pending"


@pytest.mark.parametrize("status", ["queued", "running", "waiting"])
async def test_taking_back_incubation_keeps_independent_test(wired, status):
    svc, repo, runtime, _ = wired
    req = await accepted_request(svc, budget_limit="7")
    draft = await platform_draft(svc, str(req.id), manifest())
    await svc.review_rules(str(draft.id), "reviewer")
    grant = await authorize_test(svc, draft, "8.50")
    detail = f"/api/admin/v1/knowbot-requests/{req.id}"
    async with client() as c:
        c.cookies.set(ADMIN_SID, "incubation")
        await claim(c, "incubation")
        c.cookies.set(ADMIN_SID, "testing")
        row, _ = await claim(c, "tests")
        test = await svc.start_test(str(draft.id), timeout_seconds=600)
        await repo.update_test(test.id, status=status)
        before = await repo.get_test(test.id)
        assert before and before.budget_limit == "8.50"

        await revoke(KnowbotPlatformService(repo), OWNER, str(req.id))

        assert await repo.get_test(test.id) == before
        assert await repo.get_grant(grant.id) == grant
        assert len(runtime.started) == 1 and not runtime.cancelled
        counts = (await c.get("/api/admin/v1/knowbot-counts")).json()["counts"]
        assert counts == {"tests": 1}
        visible = (await c.get(detail, params={"item_id": row["item_id"]})).json()
        assert not visible["versions"]
        assert [t["test_id"] for t in visible["tests"]] == [str(test.id)]
        c.cookies.set(ADMIN_SID, "incubation")
        assert (await c.get(detail)).status_code == 404
        assert not (await c.get(QUEUE)).json()["items"]


async def test_reassignment_while_checking_computer_cannot_start_a_run(
    wired, monkeypatch
):
    svc, repo, runtime, _ = wired
    req = await accepted_request(svc)
    draft = await platform_draft(svc, str(req.id), manifest())
    await authorize_test(svc, draft)
    async with client() as c:
        c.cookies.set(ADMIN_SID, "delivery")
        rules, _ = await claim(c, "delivery", "rules")
        summary = await c.get(
            f"/api/admin/v1/knowbot-requests/{req.id}",
            params={"item_id": rules["item_id"]},
        )
        assert summary.status_code == 200 and summary.json()["grants"] == []
        await svc.review_rules(str(draft.id), "reviewer")
        c.cookies.set(ADMIN_SID, "testing")
        row, _ = await claim(c, "tests")
        lookup = svc._authors_computer

        async def during_check(draft_id):
            body = dict(
                item_id=row["item_id"],
                operation_id=str(uuid4()),
                revision=1,
                action="release",
                reason="handoff",
            )
            released = await c.post(QUEUE + "/" + str(req.id), json=body, headers=ADMIN)
            assert released.status_code == 200
            await claim(c, "tests")
            return await lookup(draft_id)

        monkeypatch.setattr(svc, "_authors_computer", during_check)
        start = f"/api/admin/v1/knowbot-drafts/{draft.id}/test"
        response = await c.post(start, headers=ADMIN, json={"timeout_seconds": 600})
        assert response.status_code == 409
        assert not runtime.started and not repo.tests


async def test_scoped_cursor_and_link_never_read_a_different_application(wired):
    svc, repo, *_ = wired
    for index in range(3):
        body = KnowbotRequestIn.model_validate(
            request_body(title=f"application {index}")
        )
        await svc.submit(OWNER, body)
    ids = sorted(str(rid) for rid in repo.requests)
    async with client() as c:
        c.cookies.set(ADMIN_SID, "incubation")
        filters = dict(
            view="available",
            limit=2,
            column="acceptance",
            kind="incubate",
            due="undated",
        )
        first = (await c.get(QUEUE, params=filters)).json()
        assert [row["request_id"] for row in first["items"]] == ids[:2]
        assert "title" not in str(first) and "idea" not in str(first)
        after = filters | {"after": first["next"]}
        last = (await c.get(QUEUE, params=after)).json()
        assert [row["request_id"] for row in last["items"]] == ids[2:]
        assert last["next"] is None
        assert not (await c.get(QUEUE, params=filters | {"due": "dated"})).json()[
            "items"
        ]
        for row in first["items"]:
            body = dict(
                item_id=row["item_id"],
                operation_id=str(uuid4()),
                revision=0,
                action="claim",
            )
            assert (
                await c.post(QUEUE + "/" + row["request_id"], json=body, headers=ADMIN)
            ).status_code == 200
        assert (await c.get(QUEUE, params=after)).status_code == 409
        assert (await c.get("/api/admin/v1/knowbot-counts")).json()["counts"][
            "acceptance"
        ] == 2
        board = "/api/admin/v1/knowbot-board/acceptance"
        assert not (await c.get(board)).json()["items"]
        target = ids[0] + ":1"
        [selected] = (await c.get(board, params={"target": target})).json()["items"]
        assert selected["request_id"] == ids[0]
        assert selected["item_id"] == first["items"][0]["item_id"]
        assert not (
            await c.get(board, params={"target": target, "item_id": row["item_id"]})
        ).json()["items"]
        assert len(repo.assignments) == 2


@pytest.mark.parametrize(
    ("incubate", "test", "withdraw_first"),
    [
        (False, False, None),
        (False, True, "test"),
        (True, False, "incubate"),
        (True, True, "test"),
        (True, True, "incubate"),
    ],
)
async def test_each_grant_has_its_own_counts_detail_and_revocation(
    wired, incubate, test, withdraw_first
):
    svc, repo, runtime, _ = wired
    platform = KnowbotPlatformService(repo)
    if incubate:
        req = await accepted_request(svc, budget_limit="7")
        draft = await platform_draft(svc, str(req.id), manifest())
    else:
        body = request_body(mode="self")
        body.pop("budget_limit")
        req = await svc.submit(OWNER, KnowbotRequestIn.model_validate(body))
        draft = await repo.create_draft(
            request_id=req.id,
            request_version=1,
            revision=1,
            version="1",
            manifest=manifest(),
            mode="self",
        )
    await svc.review_rules(str(draft.id), "reviewer")
    test_grant = await authorize_test(svc, draft, "8.50") if test else None
    granted = {"incubate": incubate, "test": test}
    detail = f"/api/admin/v1/knowbot-requests/{req.id}"
    scopes = (("incubation", "incubation", "incubate"), ("testing", "tests", "test"))
    async with client() as c:
        owned = {}
        for login, column, kind in scopes:
            c.cookies.set(ADMIN_SID, login)
            visible = (await c.get(QUEUE, params={"view": "available"})).json()["items"]
            if granted[kind]:
                assert [row["kind"] for row in visible] == [kind]
                row, _ = await claim(c, column, kind)
                owned[kind] = row["item_id"]
            else:
                assert visible == []

        async def verify(active):
            for login, column, kind in scopes:
                c.cookies.set(ADMIN_SID, login)
                counts = (await c.get("/api/admin/v1/knowbot-counts")).json()["counts"]
                mine = (await c.get(QUEUE)).json()["items"]
                assert counts[column] == len(mine) == int(kind in active)
                res = await c.get(detail)
                rows = (await c.get(f"/api/admin/v1/knowbot-board/{column}")).json()[
                    "items"
                ]
                if kind not in active:
                    assert res.status_code == 404 and not rows
                    continue
                assert res.status_code == 200
                assert [r["item_id"] for r in rows] == [owned[kind]]
                payload = res.json()
                assert [g["kind"] for g in payload["grants"]] == [kind]
                assert bool(payload["versions"]) == (kind == "incubate")
                assert not payload["tests"]
                for other in owned.keys() - {kind}:
                    assert (
                        await c.get(detail, params={"item_id": owned[other]})
                    ).status_code == 404

        await verify(set(owned))
        if withdraw_first == "test":
            assert test_grant is not None
            await revoke(platform, OWNER, test_grant.request_id, "test")
        elif withdraw_first == "incubate":
            if test:
                await revoke(platform, OWNER, str(req.id))
            else:
                await platform.hand_back(str(req.id), "incubator")
        await verify(set(owned) - {withdraw_first})
        assert not runtime.started and not repo.tests
