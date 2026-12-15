"""Run with DELIVERY_TEST_DATABASE_URL pointing at a disposable *_tests database."""

import asyncio
from uuid import uuid4

from sqlalchemy import text

from app.application.errors.exceptions import ConcurrencyConflictError
from app.application.services.knowbot_board import KnowbotBoard
from app.application.services.lab_desk import AssignmentChange, LabDesk
from app.domain.knowbots.drafts import KnowbotRequestIn
from app.domain.security.staff_policy import VERSION
from app.infrastructure.repositories.knowbots import SqlKnowlabRepository
from app.infrastructure.repositories.lab_revocation import RELEASE
from tests.knowbot_fakes import OWNER, request_body
from tests.test_auth_routes_security import session
from tests.test_knowbot_repository_db import db as db
from tests.test_knowbot_repository_db import service


async def test_simultaneous_claim_and_verified_job_loss(db):
    def staff():
        return session("admin").principal.model_copy(
            update={
                "actor_id": uuid4(),
                "subject": str(uuid4()),
                "session_epoch": 1,
                "roles": ("knowlab.incubation",),
            }
        )

    one, two = staff(), staff()
    async with db() as conn:
        req = await service(conn).submit(
            OWNER, KnowbotRequestIn.model_validate(request_body())
        )
        [item] = await LabDesk(KnowbotBoard(SqlKnowlabRepository(conn)), one).items()

    async def claim(person):
        body = AssignmentChange(
            action="claim", revision=0, item_id=item.id, operation_id=uuid4()
        )
        async with db() as conn:
            desk = LabDesk(KnowbotBoard(SqlKnowlabRepository(conn)), person)
            try:
                event = await desk.change(req.id, body)
            except ConcurrencyConflictError:
                return None
            assert await desk.change(req.id, body) == event
            return person

    results = await asyncio.gather(claim(one), claim(two))
    [winner] = [r for r in results if r is not None]
    async with db() as conn, conn.begin():
        board = KnowbotBoard(SqlKnowlabRepository(conn))
        assert len(await LabDesk(board, winner).mine()) == 1
        for _ in range(2):
            await conn.execute(
                text(RELEASE),
                dict(
                    actor=winner.actor_id,
                    epoch=1,
                    jobs=["knowlab.testing"],
                    policy=VERSION,
                ),
            )
        assert await LabDesk(board, winner).mine() == []
        assert (
            await conn.scalar(text("SELECT count(*) FROM knowbot_assignment_event"))
            == 2
        )
        assert await conn.scalar(text("SELECT count(*) FROM knowbot_acceptance")) == 0
