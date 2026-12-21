"""The author can start from a frozen snapshot only without a live draft."""

import asyncio
from dataclasses import replace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.application.errors.exceptions import BadRequestError, NotFoundError
from app.application.ports.knowbots import RuntimeTestClient
from app.application.services.formal_methods import FormalMethodService
from app.application.services.method_drafts import MethodDraftService
from app.application.services.studio_copies import studio_snapshot, working_copy
from app.infrastructure.repositories.knowbots import SqlKnowlabRepository
from app.interfaces.endpoints.knowbot_routes import get_db_session
from app.main import app
from tests.test_formal_methods_db import OWNER, freeze, prepared
from tests.test_knowbot_repository_db import db as db
from tests.test_knowbot_workdraft_routes import WEB, WEB_SID, client
from tests.test_knowbot_workdraft_routes import wired as wired

pytestmark = pytest.mark.asyncio


async def test_copy_preserves_frozen_identity_and_does_not_cover_active_edits(
    db, wired, monkeypatch
):
    async def session_dependency():
        async with db() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db_session, session_dependency)
    runtime, mid, cmd = await prepared(db)
    frozen = await freeze(db, runtime, mid, cmd)
    url = f"/api/web/v1/method-units/{mid}/formal-versions/1/working-copy"
    draft = f"/api/web/v1/method-drafts/{mid}"
    async with client() as c:
        c.cookies.set(WEB_SID, "member")

        async def basis():
            view = await c.get(url)
            assert view.status_code == 200, view.text
            data = view.json()
            assert data["next_version"] == 2 and "validation" not in data
            return data["active"], dict(
                digest=data["reference"]["digest"],
                workdraft_id=data["workdraft_id"],
                revision=data["revision"],
            )

        async def copy(body):
            return await c.put(url, headers=WEB, json=body)

        active, before = await basis()
        assert active
        assert (await copy(before)).status_code == 409
        assert (
            await c.post(
                "/api/web/v1/method-drafts/from-handoff",
                headers=WEB,
                json=dict(title="Faked", goal="review"),
            )
        ).status_code in {404, 405}
        assert (
            await c.delete(draft, headers=WEB, params={"revision": cmd.revision})
        ).status_code == 204
        active, body = await basis()
        assert not active and body["revision"] > cmd.revision
        assert (await c.put(url, json=body)).status_code == 403
        assert (await copy(before)).status_code == 409
        assert (await copy({**body, "digest": "sha256:" + "0" * 64})).status_code == 409
        assert (await copy({**body, "workdraft_id": str(uuid4())})).status_code == 409
        assert (await copy({**body, "draft_contract": {}})).status_code == 422
        assert (await c.get(draft)).status_code == 404

        first, retry = await asyncio.gather(copy(body), copy(body))
        assert first.status_code == retry.status_code == 200, (first.text, retry.text)
        assert first.json() == retry.json()
        saved = (await c.get(draft)).json()
        assert saved["draft_contract"] == frozen.provenance["studio_draft"]
        assert (
            saved["definition_digest"] == frozen.digest and saved["provenance_verified"]
        )
        assert saved["workdraft_id"] != str(frozen.source_workdraft_id)
        assert not saved["request_id"] and saved["revision"] == body["revision"] + 1
        patch = dict(revision=cmd.revision, elements=dict(purpose="older tab"))
        assert (await c.patch(draft, headers=WEB, json=patch)).status_code == 409
        patch.update(
            revision=saved["revision"], elements=dict(purpose="Author's changes")
        )
        assert (await c.patch(draft, headers=WEB, json=patch)).status_code == 200
        assert (await copy(body)).status_code == 409
        active, latest = await basis()
        assert active and (await copy(latest)).status_code == 409
        assert (await c.get(draft)).json()["draft_contract"][
            "purpose"
        ] == "Author's changes"

        # Deleting the new draft before it has an anchor leaves a unique slot.
        assert (
            await c.delete(draft, headers=WEB, params={"revision": latest["revision"]})
        ).status_code == 204
        active, again = await basis()
        assert not active and (await copy(body)).status_code == 409
        assert (await copy(again)).status_code == 200
        assert (await c.get(draft)).json()["revision"] == again["revision"] + 1
    async with db() as session:
        repo = SqlKnowlabRepository(session)
        assert await repo.method_version(mid, 1) == frozen
        assert await repo.method_head(mid) == 1
        assert len(await repo.list_method_workdrafts(OWNER)) == 1
        old = await repo.get_workdraft(cmd.request_id)
        assert old and old.retired_studio_draft
        new = await MethodDraftService(repo).ensure_runtime_anchor(OWNER, str(mid))
        assert new.id != cmd.request_id


async def test_other_author_and_mismatched_frozen_data_cannot_seed_a_revision(db):
    runtime, mid, cmd = await prepared(db)
    original = await freeze(db, runtime, mid, cmd)
    async with db() as session:
        client = Mock(spec=RuntimeTestClient)
        methods = FormalMethodService(SqlKnowlabRepository(session), client)
        with pytest.raises(NotFoundError):
            await working_copy(methods, "someone-else", mid, 1)
        with pytest.raises(NotFoundError):
            await working_copy(methods, OWNER, mid, 9)
        assert not client.mock_calls
        broken = dict(original.provenance["studio_draft"], purpose="Replaced purpose")
        with pytest.raises(BadRequestError):
            studio_snapshot(
                replace(
                    original, provenance={**original.provenance, "studio_draft": broken}
                )
            )
