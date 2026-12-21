from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_legacy_split_backend_shortcuts_are_absent() -> None:
    auth_service = (ROOT / "app/application/services/auth_service.py").read_text()
    api = (ROOT / "app/bootstrap/api.py").read_text()
    routes = (ROOT / "app/interfaces/http/routes.py").read_text()

    assert "AdminAuthService" not in auth_service
    assert "WebAuthService" not in auth_service
    assert "ADMIN_BACKEND_INTERNAL_URL" not in api
    assert "WEB_BACKEND_INTERNAL_URL" not in api
    assert 'allow_origins=["*"]' not in api
    assert "admin_auth_router" in routes and "web_auth_router" in routes


def test_interface_partition_and_dependency_direction_are_explicit() -> None:
    assert (ROOT / "app/interfaces/http/admin/auth.py").is_file()
    assert (ROOT / "app/interfaces/http/web/auth.py").is_file()
    assert (ROOT / "app/interfaces/http/web/interactions.py").is_file()
    assert (ROOT / "app/bootstrap/api.py").is_file()
    assert (ROOT / "app/bootstrap/worker.py").is_file()
    assert (ROOT / "app/bootstrap/scheduler.py").is_file()
    assert (ROOT / "app/bootstrap/migration.py").is_file()
    assert (ROOT / "app/infrastructure/repositories/outbox.py").is_file()
    assert (ROOT / "app/infrastructure/security/service_identity.py").is_file()

    application_sources = "\n".join(
        path.read_text() for path in (ROOT / "app/application").rglob("*.py")
    )
    assert "app.interfaces" not in application_sources


def test_one_linear_canonical_migration_chain() -> None:
    revisions = sorted(
        path
        for path in (ROOT / "alembic/versions").glob("*.py")
        if path.name != "__init__.py"
    )
    assert [path.name for path in revisions] == [
        "20260726_0001_auth_identity.py",
        "20260801_0002_outbox_primitives.py",
        "20260911_0003_durable_delivery.py",
        "20261016_0004_knowbots.py",
        "20261016_0005_knowbot_datasets.py",
        "20261016_0006_knowbot_questions.py",
        "20261018_0007_question_route.py",
        "20261019_0008_knowbot_amendments.py",
        "20261019_0009_knowbot_test_outputs.py",
        "20261019_0010_knowbot_consent_version.py",
        "20261023_0011_knowbase_items.py",
        "20261024_0012_knowbot_lifecycle.py",
        "20261025_0013_auth_user_by_subject.py",
        "20261028_0014_test_sets.py",
        "20261028_0015_self_tests.py",
        "20261028_0016_drop_manifest_v1.py",
        "20261028_0017_workdrafts.py",
        "20261028_0018_incubations.py",
        "20261029_0019_platform_grants.py",
        "20261029_0020_workdraft_proposals.py",
        "20261029_0021_request_origin.py",
        "20261029_0022_workdraft_data_formats.py",
        "20261030_0023_deliveries.py",
        "20261101_0024_incubation_request_unique_key.py",
        "20261102_0025_author_methods.py",
        "20261103_0026_manual_release.py",
        "20261115_0027_formal_test_suites.py",
        "20261120_0028_method_graph_indexes.py",
        "20261120_0029_method_search_pages.py",
        "20261126_0030_method_draft_v2_and_slot_domains.py",
        "20261127_0031_drop_retired_author_history.py",
        "20261128_0032_trial_poll_order.py",
        "20261128_0033_formal_trial_binding.py",
        "20261215_0034_identity_binding.py",
        "20261215_0035_lab_assignment.py",
        "20261215_0036_lab_conflict.py",
        "20261217_0037_round_grant.py",
        "20261220_0038_tool_candidates.py",
        "20261221_0039_program_reviews.py",
        "20261221_0040_review_entries.py",
    ]
    contents = [path.read_text() for path in revisions]
    assert sum("down_revision = None" in content for content in contents) == 1
    assert 'down_revision = "20260726_0001"' in contents[1]
    assert 'down_revision = "20261024_0012"' in contents[12]
    assert 'down_revision = "20261028_0018"' in contents[18]
    assert 'down_revision = "20261029_0019"' in contents[19]
    assert 'down_revision = "20261029_0020"' in contents[20]
    assert 'down_revision = "20261029_0021"' in contents[21]
    assert 'down_revision = "20261029_0022"' in contents[22]
    assert 'down_revision = "20261030_0023"' in contents[23]


def test_runtime_image_context_excludes_credentials_and_tests() -> None:
    dockerignore = (ROOT.parent / ".dockerignore").read_text().splitlines()
    assert "app/.env" in dockerignore
    assert "app/.env.*" in dockerignore
    assert "app/tests" in dockerignore


def test_package_version_matches_the_formal_release() -> None:
    """源码版本必须等于正式发布版本 2.0.0。

    2026-08-13 的 Architecture v2 正式发布采用 exact-digest-alias 晋升：
    不重建镜像，给已通过 R7 门禁的 digest 打 `2.0.0` 别名
    历史 R7 发布清单：
    k8s:sunmoonai/docs/legacy-backlog/verification-index.md。
    本测试钉住源码侧的版本字符串，使 `/api/version` 与该别名一致。

    本测试的前身 `test_candidate_does_not_claim_the_formal_release` 禁止源码写
    `2.0.0`，那是 2026-08-01 重构期的护栏；发布已于 8-13 完成，护栏反向。
    """
    project = (ROOT / "pyproject.toml").read_text()
    assert 'version = "2.0.0"' in project
    assert "dev0" not in project

    # uv.lock 与 pyproject 必须同步，否则 Dockerfile 的 `uv sync --frozen` 会失败
    match = re.search(r'^name = "(.+?)"', project, re.M)
    assert match
    name = match.group(1)
    lock = (ROOT / "uv.lock").read_text()
    assert re.search(rf'name = "{re.escape(name)}"\nversion = "2\.0\.0"\n', lock)

    # 版本只能来自包元数据，不得在代码里硬写
    api = (ROOT / "app/bootstrap/api.py").read_text()
    assert 'version="2.0.0"' not in api
    assert f'version("{name}")' in api
