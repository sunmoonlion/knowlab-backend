"""工作稿资料格式迁移 0022。旧稿补空值，保留既有选材、格式与顺序，
编辑其他格后再读，核对后台任务筛选和降级。"""

from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import text

from app.application.services.knowbot_workdraft import KnowbotWorkdraftService
from app.infrastructure.repositories.knowbots import SqlKnowlabRepository
from app.infrastructure.storage.postgres import make_session_factory
from tests.test_knowbot_repository_db import ROOT, _drop, _run, _schema, _versions

TARGET = ROOT / "alembic/versions/20261029_0022_workdraft_data_formats.py"
# 真仓储读的是最新的表：再往上补后面的迁移
LATER = [p for p in _versions() if p.stem > TARGET.stem]
OWNER = "user-123"
REQUEST = uuid.UUID(int=7)


async def _all(c, sql: str) -> list:  # type: ignore[no-untyped-def]
    return [tuple(r) for r in (await c.execute(text(sql))).all()]


@pytest.mark.asyncio
async def test_data_formats_migrate_and_are_kept_by_the_real_repository() -> None:
    engine, schema = await _schema("20261029_0021_request_origin")
    try:
        async with engine.begin() as c:
            await c.execute(
                text(
                    "INSERT INTO knowbot_request (id, owner_subject, title, runtime,"
                    " idea, cases, incubation_mode) VALUES (:r, :o, '财务分析与预测',"
                    ' \'knowbench\', \'{"kind": "question", "question": "q"}\','
                    " '[]', 'self')"
                ),
                {"r": REQUEST, "o": OWNER},
            )
            await c.execute(
                text(
                    "INSERT INTO knowbot_request_version (request_id, version, idea,"
                    " cases, consent_version, created_by) VALUES (:r, 1, '{}', '[]',"
                    " 2, :o)"
                ),
                {"r": REQUEST, "o": OWNER},
            )
            await c.execute(
                text(
                    "INSERT INTO knowbot_workdraft (id, request_id, owner_subject,"
                    " body, revision) VALUES (gen_random_uuid(), :r, :o,"
                    " CAST(:b AS jsonb), 0)"
                ),
                {"r": REQUEST, "o": OWNER, "b": json.dumps({"name": ""})},
            )
        async with engine.begin() as c:
            await c.run_sync(lambda conn: _run(conn, [TARGET]))
        async with engine.begin() as c:
            assert await _all(c, "SELECT data_formats FROM knowbot_workdraft") == [
                ({},)
            ]
        async with engine.begin() as c:
            await c.run_sync(lambda conn: _run(conn, LATER))
        material = "original"
        formats = {material: {"name": "年报", "readings": ["pages", "text"]}}
        async with engine.begin() as c:
            await c.execute(
                text(
                    "UPDATE knowbot_workdraft SET body=CAST(:body AS jsonb), "
                    "data_formats=CAST(:formats AS jsonb), revision=1 "
                    "WHERE request_id=:id"
                ),
                {
                    "id": REQUEST,
                    "body": json.dumps({"name": "", "data_picks": [material]}),
                    "formats": json.dumps(formats),
                },
            )
        factory = make_session_factory(engine)
        async with factory() as session:
            picked = await SqlKnowlabRepository(session).get_workdraft(REQUEST)
        assert picked is not None
        assert picked.body["data_picks"] == [material]
        assert picked.data_formats[material]["readings"] == ["pages", "text"]
        async with factory() as session:
            works = KnowbotWorkdraftService(SqlKnowlabRepository(session))
            saved = await works.save(
                OWNER, str(REQUEST), revision=1, edits=[("name", "财务分析")]
            )
        # 存格子不动记下的格式
        assert saved.body["data_picks"] == [material]
        assert saved.data_formats == picked.data_formats == formats
        async with factory() as session:
            repo = SqlKnowlabRepository(session)
            assert await repo.list_incubations(statuses={"running"}) == []
            assert await repo.list_tests(statuses={"running", "waiting"}) == []
        async with engine.begin() as c:
            await c.run_sync(
                lambda conn: _run(conn, [*reversed(LATER), TARGET], "downgrade")
            )
        async with engine.begin() as c:
            columns = await _all(
                c,
                "SELECT column_name FROM information_schema.columns"
                " WHERE table_schema = current_schema()"
                " AND table_name = 'knowbot_workdraft'"
                " AND column_name = 'data_formats'",
            )
            assert columns == []
    finally:
        await _drop(engine, schema)
