"""An accepted assignment may discuss two authorized interfaces, never edit a tool."""

from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.application.errors.exceptions import ConcurrencyConflictError, NotFoundError
from app.application.services.formal_methods import FormalMethodService
from app.application.services.knowbot_board import KnowbotBoard
from app.application.services.knowbot_platform import KnowbotPlatformService
from app.application.services.lab_desk import AssignmentChange, LabDesk
from app.application.services.method_drafts import (
    CreateMethodDraftIn,
    MethodDraftService,
    StudioEdit,
)
from app.application.services.program_reviews import ProgramReviews, pin
from app.domain.knowbots.platform_grants import GrantWithdrawal, PlatformIncubationIn
from app.domain.knowbots.program_binding import direct_ports
from app.domain.knowbots.program_review import (
    ProgramDecision,
    ReviewChoice,
    SuggestProgram,
)
from app.domain.knowbots.tool_candidate import ToolBinding
from app.infrastructure.external.knowbot_clients import RuntimeTestClients
from app.infrastructure.repositories.knowbots import SqlKnowlabRepository
from tests.knowbot_fakes import OWNER, all_clear, distinct_accounts
from tests.test_auth_routes_security import session
from tests.test_knowbot_repository_db import ROOT, _run, service
from tests.test_knowbot_repository_db import db as db
from tests.test_workshop_editor_db import assets


def edit(program, revision, proposal_id=None):
    contract, _, _ = assets()
    assert program.program_access
    ports = direct_ports(program)
    binding = ToolBinding(
        inputs=ports["inputs"],
        outputs=ports["outputs"],
        instructions="Private author instructions",
        stop_conditions=("Private stop conditions",),
        entry=program.entry,
        contract_digest=program.contract_digest,
        program_access=program.program_access,
        ai_role="not_required",
    )
    return StudioEdit(
        revision=revision,
        program_proposal_id=proposal_id,
        elements={
            "procedure": binding.procedure(
                dict(program.model_dump(mode="json"), program_contract=contract)
            )
        },
        program_access=program.program_access,
        program_contract_digest=program.contract_digest,
    )


@pytest.mark.parametrize(
    "outcome",
    [
        "accept",
        "reject",
        "operator",
        "revision",
        "withdraw",
        "release",
        "revoke",
        "lost",
    ],
)
async def test_proposal_only_for_an_accepted_assignment(db, outcome):
    async with db() as conn:
        staff = session("admin").principal.model_copy(
            update={
                "actor_id": uuid4(),
                "subject": str(uuid4()),
                "session_epoch": 1,
                "roles": ("knowlab.incubation",),
            }
        )
        for actor, sub, org, surface in [
            (staff.actor_id, staff.subject, "sunmoon-staff", "admin"),
            (uuid4(), OWNER, "customers", "web"),
        ]:
            await conn.execute(
                text("""
                INSERT INTO auth_user
                    (id,subject,issuer,roles,scopes,organization,surface,active)
                VALUES (:id,:sub,:iss,'[]','[]',:org,:surface,true)
            """),
                dict(id=actor, sub=sub, iss=staff.issuer, org=org, surface=surface),
            )
        await conn.commit()
        repo = SqlKnowlabRepository(conn)
        runtime = RuntimeTestClients()
        methods = FormalMethodService(repo, runtime)
        drafts = MethodDraftService(repo)
        platform = KnowbotPlatformService(repo)
        _, source, original = assets()
        original = original.model_copy(update={"version": 2})
        replacement = original.model_copy(
            update={"version": 3, "digest": "sha256:" + "d" * 64}
        )

        def interface(engine, subject, sid, version, digest, entry):
            assert entry in (original.entry, "function:other")
            assert subject == OWNER and sid == original.source_id
            assert version in (2, 3)
            return {2: original, 3: replacement}[version]

        runtime.program_interface = AsyncMock(side_effect=interface)
        runtime.formal_method_sources = AsyncMock(
            return_value={
                "items": [
                    {**source, "version": str(p.version), "digest": p.digest}
                    for p in (original, replacement)
                ]
            }
        )
        view = await drafts.create(
            OWNER, CreateMethodDraftIn(title="Orders", method_kind="tool")
        )
        mid = view["method_id"]
        saved = await methods.edit_from_studio(
            OWNER, mid, edit(original, view["revision"])
        )
        rev = saved["revision"]
        req = await drafts.ensure_runtime_anchor(OWNER, mid)
        rid = str(req.id)
        service_reviews = ProgramReviews(methods)
        assert await service_reviews.author(OWNER, mid, rev) is None
        grant = await platform.ask_platform(
            OWNER,
            rid,
            PlatformIncubationIn.model_validate({"agree": True, "budget_limit": "2"}),
        )
        assert await service_reviews.author(OWNER, mid, rev) is None
        await service(conn).accept(rid, 1, all_clear(), "acceptor")
        desk = LabDesk(KnowbotBoard(repo), staff, distinct_accounts)
        [listed] = await desk.items()
        event = await desk.change(
            req.id,
            AssignmentChange(
                action="claim", revision=0, item_id=listed.id, operation_id=uuid4()
            ),
        )
        [item] = await desk.mine()
        with pytest.raises(NotFoundError):
            await service_reviews.author("other", mid, rev)
        assert (await service_reviews.operator(desk, item))["review"] is None
        ctx = await service_reviews.author(OWNER, mid, rev)
        assert ctx and ctx.grant.expires_at
        choice = ReviewChoice(
            grant_id=grant.id,
            deadline=ctx.grant.expires_at,
            request_version=1,
            revision=rev,
            previous=None,
            candidate=pin(replacement),
        )
        with pytest.raises(ConcurrencyConflictError):
            await service_reviews.choose(
                OWNER,
                mid,
                choice.model_copy(
                    update={
                        "candidate": pin(replacement).model_copy(
                            update={"source_id": uuid4()}
                        )
                    }
                ),
            )
        with pytest.raises(ConcurrencyConflictError):
            await service_reviews.choose(
                OWNER,
                mid,
                choice.model_copy(
                    update={
                        "candidate": pin(replacement).model_copy(
                            update={"entry": "function:other"}
                        )
                    }
                ),
            )
        scoped = await service_reviews.choose(OWNER, mid, choice)
        if outcome == "accept":
            path = ROOT / "alembic/versions/20261221_0040_review_entries.py"
            with pytest.raises(DBAPIError, match="Preserve author selections"):
                async with conn.begin_nested():
                    await conn.run_sync(
                        lambda s: _run(s.connection(), [path], "downgrade")
                    )
            with pytest.raises(DBAPIError, match="review_entries"):
                async with conn.begin_nested():
                    await conn.execute(
                        text(
                            "UPDATE knowbot_program_review "
                            "SET candidate=candidate-'entry'"
                        )
                    )
            await conn.rollback()
        with pytest.raises(ConcurrencyConflictError):
            await service_reviews.choose(OWNER, mid, choice)
        review_id = UUID(scoped["previous"])
        pair = (await service_reviews.operator(desk, item))["review"]
        assert (
            isinstance(pair, dict)
            and pair["current"] == 2
            and pair["candidate"]["version"] == 3
        )
        assert "Private" not in str(pair) and "source_id" not in str(pair)
        suggest = SuggestProgram(
            review_id=review_id,
            assignment=event.operation_id,
            revision=rev,
            reason="Handle another warehouse",
        )
        with pytest.raises(ConcurrencyConflictError):
            await service_reviews.operator(
                desk,
                item,
                suggestion=suggest.model_copy(update={"assignment": uuid4()}),
            )
        pid = UUID(
            (await service_reviews.operator(desk, item, suggestion=suggest))[
                "proposal_id"
            ]
        )
        with pytest.raises(ConcurrencyConflictError):
            await service_reviews.operator(desk, item, suggestion=suggest)
        assert (await drafts.get(OWNER, mid))["source"]["version"] == "2"
        adopt = edit(replacement, rev, pid)
        if outcome == "accept":
            with pytest.raises(ConcurrencyConflictError):
                await methods.edit_from_studio(OWNER, mid, edit(original, rev, pid))
            saved = await methods.edit_from_studio(OWNER, mid, adopt)
            assert saved["source"]["version"] == "3" and saved["revision"] == rev + 1
            pair = (await service_reviews.operator(desk, item))["review"]
            assert (
                isinstance(pair, dict)
                and pair["current"] == 3
                and pair["proposal"]["state"] == "accepted"
            )
            with pytest.raises(ConcurrencyConflictError):
                await service_reviews.operator(desk, item, withdraw=pid)
        elif outcome == "reject":
            await service_reviews.reject(
                OWNER,
                mid,
                ProgramDecision(
                    review_id=review_id, proposal_id=pid, revision=rev, action="reject"
                ),
            )
        elif outcome == "operator":
            await service_reviews.operator(desk, item, withdraw=pid)
        elif outcome == "revision":
            await methods.edit_from_studio(
                OWNER, mid, StudioEdit(revision=rev, elements={"title": "Changed"})
            )
            assert (await service_reviews.operator(desk, item))["review"] is None
        elif outcome == "withdraw":
            await service_reviews.choose(
                OWNER,
                mid,
                choice.model_copy(update={"previous": review_id, "candidate": None}),
            )
            assert (await service_reviews.operator(desk, item))["review"] is None
        elif outcome == "release":
            await desk.change(
                req.id,
                AssignmentChange(
                    action="release",
                    revision=1,
                    item_id=listed.id,
                    operation_id=uuid4(),
                    reason="Transfer",
                ),
            )
            with pytest.raises(NotFoundError):
                await service_reviews.operator(desk, item)
        elif outcome == "revoke":
            impact = await platform.impact(OWNER, grant.id)
            assert impact.proposals == 1
            await platform.withdraw(
                OWNER, grant.id, GrantWithdrawal(revision=impact.revision, confirm=True)
            )
            with pytest.raises(NotFoundError):
                await service_reviews.operator(desk, item)
        else:
            runtime.program_interface = AsyncMock(
                side_effect=ConcurrencyConflictError(
                    "Revoked", code="method_resource_changed"
                )
            )
            with pytest.raises(ConcurrencyConflictError):
                await service_reviews.operator(desk, item)
        with pytest.raises(ConcurrencyConflictError):
            await methods.edit_from_studio(OWNER, mid, adopt)
        final = await drafts.get(OWNER, mid)
        assert final["source"]["version"] == ("3" if outcome == "accept" else "2")
        assert len(await repo.list_proposals(req.id)) == 1
