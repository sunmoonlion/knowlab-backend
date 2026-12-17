"""The same request can have a pending test and a separately expiring mandate."""

from datetime import timedelta

from app.infrastructure.repositories.grant_index import read_grants
from app.infrastructure.repositories.knowbots import SqlKnowlabRepository
from tests.test_knowbot_platform_db import AT, DRAFT, OWNER, _grant, _rows
from tests.test_knowbot_repository_db import db as db


async def test_authorized_mandates_and_handover(db):
    async with db.begin() as s:
        await _rows(s)
        repo = SqlKnowlabRepository(s)
        active = _grant("incubate")
        await repo.add_grant(active)
        await repo.set_incubation_mode(active.request_id, "platform")
        await repo.add_grant(_grant("test", DRAFT))
        await repo.update_grant(
            active.id, status="active", expires_at=AT + timedelta(days=2)
        )
        [current] = (await read_grants(s, OWNER, AT, "active", 3)).items
        assert current.kind == "incubate" and current.action == "review"
        assert (await read_grants(s, OWNER, AT, "expiring", 1)).items == [current]
        [other] = (await read_grants(s, OWNER, AT, "attention", 3)).items
        assert other.kind == "test" and other.state == "pending"
        assert not (await read_grants(s, "other", AT, None, 1, current.pin)).items
        later = AT + timedelta(days=2)
        [expired] = (await read_grants(s, OWNER, later, "history", 3)).items
        assert expired.state == "expired" and expired.action == "inspect"
        assert "budget" not in expired.model_dump_json()
        await repo.update_grant(active.id, status="ended", ended_at=AT)
        [ended] = (await read_grants(s, OWNER, AT, None, 1, current.pin)).items
        assert ended.revision != current.revision and ended.state == "ended"
        assert not (await read_grants(s, OWNER, AT, "active", 1, current.pin)).items
        assert (await read_grants(s, OWNER, AT, "attention", 1)).items == [other]
