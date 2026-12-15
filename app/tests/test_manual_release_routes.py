"""Release authority is enforced server-side; web identity cannot approve."""

import httpx

import app.interfaces.http.middleware.auth as auth_middleware
from app.interfaces.endpoints import knowbot_routes
from app.main import app, settings
from tests.staff_fixtures import assign_case, directory, staff_login
from tests.test_auth_routes_security import FakeAuthService
from tests.test_auth_routes_security import session as browser_session
from tests.test_knowbot_repository_db import db as db
from tests.test_knowbot_workdraft_routes import ADMIN_SID, CSRF, WEB, WEB_SID
from tests.test_manual_release_db import approve, candidate, manual


async def test_manual_release_roles_csrf_owner_and_exact_package(
    db, monkeypatch, tmp_path
):
    directory(monkeypatch, "delivery", "testing")
    _, _, _, draft, payload = await candidate(db)
    monkeypatch.setattr(
        auth_middleware,
        "web_auth_service",
        FakeAuthService(
            {
                "member": browser_session("web", "profile:read"),
            }
        ),
    )
    monkeypatch.setattr(
        auth_middleware,
        "admin_auth_service",
        FakeAuthService(
            {
                "admin": staff_login(browser_session("admin"), "testing"),
                "author-releaser": staff_login(browser_session("admin"), "delivery"),
                "releaser": staff_login(
                    browser_session("admin"), "delivery", subject="release-person"
                ),
            }
        ),
    )
    async with db() as session:
        app.dependency_overrides[knowbot_routes.manual_release_service] = lambda: (
            manual(session)
        )
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                url = f"/api/web/v1/knowbot-drafts/{draft.id}/manual-release"
                from tests.knowbot_fakes import OWNER

                client.cookies.set(WEB_SID, "member")
                assert (
                    await client.post(
                        url, json=payload.model_dump(mode="json"), headers=WEB
                    )
                ).status_code == 404
                prepared = await manual(session).request(OWNER, str(draft.id), payload)
                identifier = prepared.id
                admin_url = f"/api/admin/v1/knowbot-manual-releases/{identifier}"
                assert (await client.get(admin_url)).status_code == 401
                client.cookies.set(ADMIN_SID, "admin")
                assert (await client.get(admin_url)).status_code == 403
                client.cookies.set(ADMIN_SID, "releaser")
                detail = await client.get(admin_url)
                assert detail.status_code == 200, detail.text
                assert detail.json()["manifest"] == draft.manifest
                decision = admin_url + "/decision"
                body = approve().model_dump(mode="json")
                assert (await client.post(decision, json=body)).status_code == 403
                headers = {
                    "Origin": settings.browser_profile("admin").frontend_origins[0],
                    "X-CSRF-Token": CSRF,
                }
                client.cookies.set(ADMIN_SID, "author-releaser")
                assign_case(
                    monkeypatch,
                    tmp_path,
                    "decide_manual_release",
                    OWNER,
                    release_id=identifier,
                )
                own = await client.post(decision, json=body, headers=headers)
                assert own.status_code == 403, own.text
                assert own.json()["code"] == "self_review_forbidden"
                client.cookies.set(ADMIN_SID, "releaser")
                assign_case(
                    monkeypatch,
                    tmp_path,
                    "decide_manual_release",
                    "release-person",
                    release_id=identifier,
                )
                result = await client.post(decision, json=body, headers=headers)
                assert result.status_code == 200, result.text
                assert result.json()["status"] == "approved"
                assert result.json()["decided_by"] == "release-person"
        finally:
            app.dependency_overrides.pop(knowbot_routes.manual_release_service, None)
