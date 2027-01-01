"""Both editors use the caller's current draft to open the released vocabulary."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.application.classification_replica import INDUSTRY
from app.application.services.method_drafts import (
    CreateMethodDraftIn,
    MethodDraftService,
)
from app.domain.classification import Catalog, Definition, Industry, Specialty
from app.infrastructure.external import author_method
from app.infrastructure.repositories.knowbots import SqlKnowlabRepository
from app.interfaces.endpoints.knowbot_routes import get_db_session
from app.main import app
from tests.test_knowbot_repository_db import db as db
from tests.test_knowbot_workdraft_routes import WEB, WEB_SID, client
from tests.test_knowbot_workdraft_routes import wired as wired


@pytest.mark.asyncio
async def test_user_only_sees_options_in_their_current_draft(db, wired, monkeypatch):
    async def session_dependency():
        async with db() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db_session, session_dependency)
    current = Catalog(
        3,
        Definition(
            program=1,
            term=INDUSTRY,
            industries=(
                Industry(
                    code="ind_review",
                    label="Review",
                    meaning="Review",
                    boundary="Review",
                ),
            ),
            specialties=(
                Specialty(
                    code="spc_receipt",
                    industry="ind_review",
                    label="Receipts",
                    meaning="Review",
                    boundary="Review",
                ),
            ),
        ),
    )
    refresh = AsyncMock(return_value=current)
    monkeypatch.setattr(
        author_method, "classification_client", lambda: SimpleNamespace(refresh=refresh)
    )
    path = "/api/web/v1/method-drafts"
    body = dict(archetype="S1", method_kind="tool", title="草稿归属", purpose="核对")
    async with client() as web:
        web.cookies.set(WEB_SID, "member")
        created = (await web.post(path, json=body, headers=WEB)).json()
        mid = created["method_id"]
        url = f"{path}/{mid}"
        snap = (await web.get(url)).json()
        rev = dict(revision=created["revision"])
        async with db() as session:
            other = await MethodDraftService(SqlKnowlabRepository(session)).create(
                "other", CreateMethodDraftIn.model_validate(body)
            )
        foreign = f"{path}/{other['method_id']}/specialties"
        options = url + "/specialties"
        assert (await web.get(foreign, params=rev)).status_code == 404
        assert (
            await web.get(options, params={"revision": created["revision"] + 1})
        ).status_code == 409
        refresh.assert_not_awaited()
        response = await web.get(options, params=rev)
        assert response.status_code == 200, response.text
        assert "no-store" in response.headers["cache-control"]
        assert response.json()["classification_revision"] == 3
        [topic] = response.json()["specialties"]
        assert topic["industry"] == "ind_review" and topic["code"] == "spc_receipt"
        assert "meaning" not in topic
        refresh.side_effect = TimeoutError()
        assert (await web.get(options, params=rev)).status_code == 503
        assert (await web.get(url)).json() == snap
