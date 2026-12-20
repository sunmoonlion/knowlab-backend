"""工作稿：作者直接改、导入、复制自己的专家、预览、出一版（专家孵化方案第五、七、九至
十一节，decisions ⑮；第十五节第 1 步）。

作者本人（web端）：不是自己的名称与没有的一样，都是 404。平台孵化时运营（管理端）
看得到工作稿、能预览、能「出一版」（准专家记平台，decisions 10-29），改格子只能提议
（knowbot_proposals）；出处照样只认作者原话与作者接受的。

- 取：还没存过的名称回一份空的（revision 0），第一次存时才建。
- 存：一次可以改几格，带上读到的 revision，对不上回 409。有字的格子改了的，每格记一条
  编辑记录，出处记 `user_text`、引这条记录；字没变的格子出处照旧（接受过的建议不会因为
  挪了顺序就变成作者自己写的，反过来也一样）。
- 导入专家包、复制自己的准专家：整份换掉，记一条导入 / 复制记录，拆出的每一格引它。
- 出一版：方法层每格都要有出处、核得上；编出的清单过 knowlab 的草稿检查与 pack 结构
  自检；都过了照版本号规矩建准专家（自助，出处由程序核过）。工作稿本身不变，可以接着改
  再出一版。出处认的答过的问题含孵化的缺口，认的创意原句按各版创意重拼的种子原文核。
- 导入 skill 当种子（第十节）：存成创意的新一版（种类 skill），用例与同意照最新那一版；
  之后点「AI 起草」去拆，或照着自己写。
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError

from app.application.errors.exceptions import (
    BadRequestError,
    ConcurrencyConflictError,
    NotFoundError,
)
from app.application.ports.knowbots import (
    DraftRecord,
    KnowlabRepository,
    RequestRecord,
    WorkdraftRecord,
)
from app.application.services.knowbot_grants import live_incubation, self_acceptance
from app.application.services.knowbot_service import MAX_VERSIONS, parse_id
from app.domain.knowbots.compile import compile_manifest, decompile, pack_problems
from app.domain.knowbots.drafts import MANIFEST_SCHEMA, draft_manifest_problems
from app.domain.knowbots.incubation_rounds import seed_of
from app.domain.knowbots.managed_authoring import CODE, MESSAGE, workdraft_paths
from app.domain.knowbots.workdraft import (
    MAX_BODY_BYTES,
    MAX_EDITS,
    Problem,
    WorkdraftBody,
    apply,
    bundle_text,
    canonical,
    cells,
    empty_body,
    origins,
    record_ids,
    size_of,
    source_problems,
)

AUTHOR = "author"
# 自助出的一版：出处由程序在出版本时逐格核过（第 9.2 节），记在「核出处」那一栏
PROGRAM_REVIEWER = "system:workdraft"
MAX_PROBLEMS_SHOWN = 20


def _summary(problems: Sequence[Problem]) -> str:
    shown = [f"{p.path or 'manifest'}: {p.message}" for p in problems]
    more = len(shown) - MAX_PROBLEMS_SHOWN
    text = "; ".join(shown[:MAX_PROBLEMS_SHOWN])
    return text + (f"; and {more} more" if more > 0 else "")


def parse_body(raw: Any) -> WorkdraftBody:
    try:
        return WorkdraftBody.model_validate(raw)
    except ValidationError as exc:
        where = sorted({".".join(str(p) for p in e["loc"]) for e in exc.errors()})
        raise BadRequestError(
            "The workdraft is invalid at " + ", ".join(where[:8]),
            code="workdraft_invalid",
        ) from None


class KnowbotWorkdraftService:
    def __init__(
        self,
        repo: KnowlabRepository,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.repo = repo
        self.now = now

    async def _request(self, owner_subject: str, request_id: str) -> RequestRecord:
        request = await self.repo.get_request(parse_id(request_id, "request"))
        if request is None or request.owner_subject != owner_subject:
            raise NotFoundError("No such request", code="request_not_found")
        return request

    async def get(
        self, owner_subject: str, request_id: str
    ) -> tuple[RequestRecord, WorkdraftRecord | None]:
        """自己的名称的工作稿；还没存过的回 None（页面当空的一份，revision 0）。"""
        request = await self._request(owner_subject, request_id)
        current = await self.repo.get_workdraft(request.id)
        if current is not None and current.retired_studio_draft:
            raise NotFoundError("No such method draft", code="method_draft_not_found")
        return request, current

    async def template_seed(self, request: RequestRecord) -> dict[str, str]:
        version = await self.repo.get_version(request.id, request.latest_version)
        idea = version.idea if version else {}
        result = {}
        if idea.get("method_template"):
            result["preferred_template"] = idea["method_template"]
        goal = idea.get("question") or (idea.get("answers") or {}).get("solves")
        if isinstance(goal, str) and goal.strip():
            result["idea_goal"] = goal[:2000]
        return result

    async def origins(self, workdraft: WorkdraftRecord | None) -> dict[str, str]:
        """每格的出处是怎么来的：格子路径 → edit、import、copy、accept、question。"""
        if workdraft is None:
            return {}
        entries = await self.repo.list_workdraft_entries(record_ids(workdraft.sources))
        return origins(workdraft.sources, {e.id: e for e in entries})

    async def locked(self, request: RequestRecord, revision: int) -> WorkdraftRecord:
        """锁住这个名称，核 revision；还没有的建一份空的（在同一个事务里）。"""
        await self.repo.lock_request(request.id)
        current = await self.repo.get_workdraft(request.id, for_update=True)
        have = 0 if current is None else current.revision
        if revision != have:
            raise ConcurrencyConflictError(
                "The workdraft changed since it was read; reload it",
                code="workdraft_revision",
            )
        if current is None:
            current = await self.repo.create_workdraft(
                request_id=request.id,
                owner_subject=request.owner_subject,
                body=empty_body(),
            )
        return current

    async def store(
        self,
        current: WorkdraftRecord,
        body: WorkdraftBody,
        sources: dict[str, Any],
        *,
        reference_changes: frozenset[str] = frozenset(),
    ) -> WorkdraftRecord:
        if current.request_id is None:
            raise BadRequestError(
                "Edit an independent method in the studio",
                code="method_reference_readonly",
            )
        if workdraft_paths(body.model_dump(mode="json")):
            raise BadRequestError(MESSAGE, code=CODE)
        before = parse_body(current.body)
        if body.formal_method and (before.method_template or body.method_template):
            # The ordinary draft remains the author's original brief until withdrawal.
            def brief(item: WorkdraftBody):
                return item.model_dump(exclude={"formal_method", "collaboration"})

            if brief(body) != brief(before):
                raise BadRequestError(
                    "Withdraw the formal draft before changing its brief",
                    code="method_template_locked",
                )
        old_refs, new_refs = before.method_refs or {}, body.method_refs or {}
        old_steps = {s.id: s for s in before.steps}
        new_steps = {s.id: s for s in body.steps}
        for alias in old_refs.keys() | new_refs.keys():
            if alias not in reference_changes and (
                old_refs.get(alias) != new_refs.get(alias)
                or old_steps.get(alias) != new_steps.get(alias)
            ):
                raise BadRequestError(
                    "Change a referenced method through an explicit version binding",
                    code="method_reference_readonly",
                )
        await self.method_sources(current.owner_subject, body)
        doc = body.model_dump(mode="json", by_alias=True)
        if size_of(doc) > MAX_BODY_BYTES:
            raise BadRequestError(
                f"The workdraft is larger than {MAX_BODY_BYTES} bytes",
                code="workdraft_too_large",
            )
        await self.repo.update_workdraft(
            current.id, body=doc, sources=sources, revision=current.revision + 1
        )
        found = await self.repo.get_workdraft(current.request_id)
        assert found is not None
        return found

    async def method_sources(self, owner: str, body: WorkdraftBody) -> dict[str, Any]:
        """Resolve exact versions; never consult a mutable latest-version pointer."""
        from app.domain.knowbots.method_composition import validate_sources

        snapshots: dict[str, Any] = {}
        for alias, ref in (body.method_refs or {}).items():
            record = await self.repo.method_version(ref.method_id, ref.version)
            if record is None or record.owner_subject != owner:
                raise NotFoundError("No such method version", code="method_not_found")
            if record.digest != ref.digest:
                raise ConcurrencyConflictError(
                    "Method digest differs", code="method_integrity"
                )
            snapshots[alias] = {
                "reference": ref.model_dump(mode="json"),
                "definition": record.definition,
            }
        try:
            validate_sources(body, snapshots)
        except (ValueError, StopIteration):
            raise BadRequestError(
                "Method projection or input binding differs from its pinned definition",
                code="method_binding_invalid",
            ) from None
        return snapshots

    async def plan_receipt(self, current: WorkdraftRecord | None):
        if current is None:
            return None
        source = current.sources.get("formal_method", {})
        if source.get("kind") != "user_confirmed":
            return None
        ids = record_ids({"formal_method": source})
        for entry in await self.repo.list_workdraft_entries(ids):
            if (
                entry.workdraft_id != current.id
                or entry.actor_subject != current.owner_subject
                or entry.path != "formal_method"
                or entry.kind != "accept"
            ):
                continue
            ref = entry.suggestion_ref or ""
            if ref.startswith(("plan:", "p1:")):
                _, base, digest, previous = ref.split(":", 3)
                return {
                    "base_revision": int(base),
                    "saved_revision": int(base) + 1,
                    "digest": digest,
                    "record_id": str(entry.id),
                    "previous_record": previous or None,
                }
        return None

    # ---------- 作者直接改 ----------
    async def save(
        self,
        owner_subject: str,
        request_id: str,
        *,
        revision: int,
        edits: Sequence[tuple[str, Any]],
        adopt_plan: bool = False,
        confirm_brief: bool = False,
    ) -> WorkdraftRecord:
        """存几格（path, value）：按顺序改，改完整份核一次形状。"""
        if not edits or len(edits) > MAX_EDITS:
            raise BadRequestError(
                f"Save 1 to {MAX_EDITS} cells at a time", code="workdraft_invalid"
            )
        if any(path == "data_picks" for path, _ in edits):
            # 挑数据走 knowbot_library.pick：要核每一份都在知识库栏里，并记下格式
            raise BadRequestError(
                "Pick data from the knowledge column, not as a cell",
                code="workdraft_path_invalid",
            )
        fingerprint = None
        if adopt_plan:
            paths = [p for p, _ in edits]
            if (
                paths.count("formal_method") != 1
                or len(set(paths)) != len(paths)
                or set(paths) - {"formal_method", "collaboration"}
            ):
                raise BadRequestError(
                    "Expected one reviewed expert draft", code="workdraft_invalid"
                )
            fingerprint = hashlib.sha256(canonical(dict(edits)).encode()).hexdigest()
        request = await self._request(owner_subject, request_id)
        async with self.repo.transaction():
            try:
                current = await self.locked(request, revision)
            except ConcurrencyConflictError:
                if adopt_plan:
                    head = await self.repo.get_workdraft(request.id)
                    if head and head.revision == revision + 1:
                        receipt = await self.plan_receipt(head)
                        if (
                            receipt
                            and receipt["base_revision"] == revision
                            and receipt["digest"] == fingerprint
                        ):
                            return head
                raise
            doc: dict[str, Any] = current.body
            for path, value in edits:
                try:
                    doc = apply(doc, path, value)
                except ValueError as exc:
                    raise BadRequestError(
                        f"Cannot save {path[:80]}: {exc}", code="workdraft_path_invalid"
                    ) from None
            body = parse_body(doc)
            if (
                body.formal_method
                and body.method_template
                and not current.body.get("formal_method")
                and any(
                    current.body.get(key)
                    for key in (
                        "steps",
                        "planning",
                        "public_capabilities",
                        "method_refs",
                    )
                )
                and not confirm_brief
            ):
                raise BadRequestError(
                    "Review the original brief before adopting this method",
                    code="method_template_brief",
                )
            before, after = cells(parse_body(current.body)), cells(body)
            if adopt_plan and (
                not body.formal_method
                or body.formal_method.definition.procedure.kind != "orchestration"
                or before.get("formal_method") == after.get("formal_method")
            ):
                raise BadRequestError(
                    "Expected a changed orchestration", code="workdraft_invalid"
                )
            sources = {p: s for p, s in current.sources.items() if p in after}
            for path, text in after.items():
                if before.get(path) == text and path in sources:
                    continue
                accepted = adopt_plan and path == "formal_method"
                previous = current.sources.get(path, {}).get("ref", "")
                entry = await self.repo.add_workdraft_entry(
                    workdraft_id=current.id,
                    kind="accept" if accepted else "edit",
                    suggestion_ref=f"plan:{revision}:{fingerprint}:{previous}"
                    if accepted
                    else None,
                    actor_subject=owner_subject,
                    actor_role=AUTHOR,
                    path=path,
                    text=text,
                )
                sources[path] = {
                    "kind": "user_confirmed" if accepted else "user_text",
                    "ref": f"record:{entry.id}",
                }
            return await self.store(current, body, sources)

    # ---------- 导入、复制 ----------
    async def _replace(
        self,
        owner_subject: str,
        request: RequestRecord,
        *,
        revision: int,
        manifest: object,
        kind: str,
        origin: str,
    ) -> tuple[WorkdraftRecord, list[str]]:
        if isinstance(manifest, dict) and manifest.get("schema") == MANIFEST_SCHEMA:
            raise BadRequestError("固定 v2 专家已退役", code="fixed_expert_retired")
        try:
            body, notes = decompile(manifest)
        except ValueError as exc:
            raise BadRequestError(str(exc)[:500], code="manifest_invalid") from None
        async with self.repo.transaction():
            current = await self.locked(request, revision)
            found = cells(body)
            extra = {}
            if kind == "import":
                digest = hashlib.sha256(canonical(manifest).encode("utf-8"))
                extra["digest"] = "sha256:" + digest.hexdigest()
            entry = await self.repo.add_workdraft_entry(
                workdraft_id=current.id,
                kind=kind,
                actor_subject=owner_subject,
                actor_role=AUTHOR,
                text=bundle_text(origin, found, **extra),
            )
            ref = {"kind": "user_text", "ref": f"record:{entry.id}"}
            # Import/copy may introduce references, but must not erase existing
            # references by replacing them with ordinary editable cells.
            introduced = frozenset(body.method_refs or {}) - frozenset(
                parse_body(current.body).method_refs or {}
            )
            stored = await self.store(
                current,
                body,
                {path: ref for path in found},
                reference_changes=introduced,
            )
        return stored, notes

    async def import_manifest(
        self, owner_subject: str, request_id: str, *, revision: int, manifest: object
    ) -> tuple[WorkdraftRecord, list[str]]:
        """导入专家包（第十节）：方法层算作者原话（页面上照实写明），工程层留进「高级」。"""
        request = await self._request(owner_subject, request_id)
        return await self._replace(
            owner_subject,
            request,
            revision=revision,
            manifest=manifest,
            kind="import",
            origin="import",
        )

    async def copy_from(
        self, owner_subject: str, request_id: str, *, revision: int, draft_id: str
    ) -> tuple[WorkdraftRecord, list[str]]:
        """拿作者自己名下的一位准专家（哪个名称的都行）作起点；别人的与没有的一样，404。"""
        request = await self._request(owner_subject, request_id)
        draft = await self.repo.get_draft(parse_id(draft_id))
        source = (
            None if draft is None else await self.repo.get_request(draft.request_id)
        )
        if draft is None or source is None or source.owner_subject != owner_subject:
            raise NotFoundError("No such draft", code="draft_not_found")
        return await self._replace(
            owner_subject,
            request,
            revision=revision,
            manifest=draft.manifest,
            kind="copy",
            origin=f"draft:{draft.id}",
        )

    # ---------- 预览、出一版 ----------
    async def _next(self, request: RequestRecord) -> tuple[str, int]:
        """（版本号 x = 已有专家的最大版本号 + 1，修订号 y 在这个名称里递增）。"""
        drafts = await self.repo.list_drafts(request_id=request.id)
        experts = await self.repo.list_experts([request.id])
        version = str(max((e.version for e in experts), default=0) + 1)
        return version, max((d.revision for d in drafts), default=0) + 1

    async def _answered(self, request: RequestRecord) -> set[str]:
        """这个名称里作者本人答过的问题（孵化的缺口、测试中的判断）。"""
        found: set[str] = set()
        for draft in await self.repo.list_drafts(request_id=request.id):
            for q in await self.repo.list_questions(draft_id=draft.id):
                if (
                    q.answered_by == "user"
                    and q.answer is not None
                    and q.kind != "tool_approval"
                ):
                    found.add(str(q.id))
        for q in await self.repo.list_gaps(request_ids=[request.id]):
            if q.answered_by == "user" and q.answer is not None:
                found.add(str(q.id))
        return found

    async def _ideas(self, request: RequestRecord) -> dict[int, str]:
        """各版创意拼成的种子原文（版本号 → 原文）：核引的创意原句。"""
        return {
            v.version: seed_of(v.idea)[1]
            for v in await self.repo.list_versions([request.id])
        }

    async def _source_problems(self, request, current, body, sources):
        entries = await self.repo.list_workdraft_entries(record_ids(sources))
        return source_problems(
            body,
            sources,
            workdraft_id=None if current is None else current.id,
            owner_subject=request.owner_subject,
            entries={e.id: e for e in entries},
            answered=await self._answered(request),
            ideas=await self._ideas(request),
        )

    async def _compile(
        self, request: RequestRecord, current: WorkdraftRecord | None, version: str
    ) -> tuple[dict[str, Any], list[Problem]]:
        body = parse_body(empty_body() if current is None else current.body)
        if body.formal_method is not None or body.method_template is not None:
            raise BadRequestError(
                "Validate and freeze this definition through formal method incubation",
                code="formal_method_requires_validation",
            )
        sources = {} if current is None else current.sources
        problems = await self._source_problems(request, current, body, sources)
        manifest, compiled = compile_manifest(
            body,
            sources,
            pack_id=f"knowlab-{request.id}",
            version=version,
            runtime=request.runtime,
            fallback_name=request.title,
            method_sources=await self.method_sources(request.owner_subject, body),
        )
        problems += compiled
        problems += [
            Problem("", p)
            for p in draft_manifest_problems(
                manifest, runtime=request.runtime, version=version
            )
        ]
        problems += pack_problems(manifest["pack"])
        return manifest, problems

    async def preview(
        self, owner_subject: str, request_id: str
    ) -> tuple[dict[str, Any], list[Problem], str]:
        """编出的清单与出不了版本的地方（不出版本）：（清单，问题，会出的版本号）。"""
        request, current = await self.get(owner_subject, request_id)
        version, _ = await self._next(request)
        manifest, problems = await self._compile(request, current, version)
        return manifest, problems, version

    async def publish(self, owner_subject: str, request_id: str) -> DraftRecord:
        """出一版（第十一节）：把关都过了才出准专家第 n 版（只增），记自助。"""
        request = await self._request(owner_subject, request_id)
        return await self._publish(request, "self")

    # ---------- 平台孵化（管理端） ----------
    async def platform_request(self, request_id: str) -> RequestRecord:
        """孵化授权已生效的名称（受理过、没撤、没过期）；其余与没有的一样，都是 404。"""
        request = await self.repo.get_request(parse_id(request_id, "request"))
        grant = (
            None
            if request is None
            else live_incubation(await self.repo.list_grants([request.id]), self.now())
        )
        if request is None or grant is None or grant.status != "active":
            raise NotFoundError("No such request", code="request_not_found")
        return request

    @staticmethod
    def _preview_token(request, current, revision, manifest) -> str:
        fields = [
            str(request.id),
            request.latest_version,
            current.revision if current else 0,
            revision,
            manifest,
        ]
        return hashlib.sha256(canonical(fields).encode()).hexdigest()

    async def operator_preview(
        self, request_id: str
    ) -> tuple[dict[str, Any], list[Problem], str, str]:
        async with self.repo.transaction():
            await self.repo.lock_request(parse_id(request_id, "request"))
            request = await self.platform_request(request_id)
            current = await self.repo.get_workdraft(request.id, for_update=True)
            version, revision = await self._next(request)
            manifest, problems = await self._compile(request, current, version)
            token = self._preview_token(request, current, revision, manifest)
            return manifest, problems, version, token

    async def operator_publish(
        self, request_id: str, preview_token: str
    ) -> DraftRecord:
        """平台模式出一版：运营点，准专家记平台（decisions 10-29）。最新一版创意要正式
        受理过（运营孵化受理了的版本）；出处照样只认作者原话与作者接受的。"""
        rid = parse_id(request_id, "request")
        async with self.repo.transaction():
            await self.repo.lock_request(rid)
            request = await self.platform_request(str(rid))
            found = await self.repo.get_acceptance(request.id, request.latest_version)
            if found is None or found.kind != "formal" or not found.accepted:
                raise ConcurrencyConflictError(
                    "Incubate only from an accepted version",
                    code="version_not_accepted",
                )
            draft_id = uuid.uuid5(request.id, f"operator-preview:{preview_token}")
            published = await self.repo.get_draft(draft_id)
            if published is not None:
                return published
            current = await self.repo.get_workdraft(request.id, for_update=True)
            if current is None:
                raise BadRequestError(
                    "The workdraft is empty", code="workdraft_invalid"
                )
            fresh = await self.repo.get_request(request.id)
            assert fresh is not None
            version, revision = await self._next(fresh)
            manifest, problems = await self._compile(fresh, current, version)
            if self._preview_token(fresh, current, revision, manifest) != preview_token:
                raise ConcurrencyConflictError(
                    "Workdraft preview has changed", code="workdraft_preview_stale"
                )
            if problems:
                raise BadRequestError(_summary(problems), code="workdraft_invalid")
            draft = await self.repo.create_draft(
                draft_id=draft_id,
                request_id=fresh.id,
                request_version=fresh.latest_version,
                revision=revision,
                version=version,
                manifest=manifest,
                mode="platform",
            )
            await self.repo.update_draft(
                draft.id,
                rules_reviewed_by=PROGRAM_REVIEWER,
                rules_reviewed_at=self.now(),
            )
        found = await self.repo.get_draft(draft.id)
        assert found is not None
        return found

    async def _publish(self, request: RequestRecord, mode: str) -> DraftRecord:
        async with self.repo.transaction():
            await self.repo.lock_request(request.id)
            current = await self.repo.get_workdraft(request.id, for_update=True)
            if current is None:
                raise BadRequestError(
                    "The workdraft is empty", code="workdraft_invalid"
                )
            fresh = await self.repo.get_request(request.id)
            assert fresh is not None
            version, revision = await self._next(fresh)
            manifest, problems = await self._compile(fresh, current, version)
            if problems:
                raise BadRequestError(_summary(problems), code="workdraft_invalid")
            draft = await self.repo.create_draft(
                request_id=fresh.id,
                request_version=fresh.latest_version,
                revision=revision,
                version=version,
                manifest=manifest,
                mode=mode,
            )
            await self.repo.update_draft(
                draft.id,
                rules_reviewed_by=PROGRAM_REVIEWER,
                rules_reviewed_at=self.now(),
            )
        found = await self.repo.get_draft(draft.id)
        assert found is not None
        return found

    # ---------- 导入 skill 当种子 ----------
    async def seed_skill(self, owner_subject: str, request_id: str, skill: str) -> int:
        """导入 skill 当种子（第十节）：存成创意的新一版（种类 skill），回版本号。用例与
        同意的测试数据说明照最新那一版（这里只换方法的种子）。"""
        if not skill.strip():
            raise BadRequestError("The skill is empty", code="skill_empty")
        request = await self._request(owner_subject, request_id)
        async with self.repo.transaction():
            await self.repo.lock_request(request.id)
            current = await self.repo.get_request(request.id)
            assert current is not None
            if current.latest_version >= MAX_VERSIONS:
                raise ConcurrencyConflictError(
                    f"At most {MAX_VERSIONS} versions", code="too_many_versions"
                )
            latest = await self.repo.get_version(current.id, current.latest_version)
            assert latest is not None
            found = await self.repo.add_version(
                request_id=current.id,
                version=current.latest_version + 1,
                idea={
                    "kind": "skill",
                    "skill": skill,
                    **(
                        {"method_template": latest.idea["method_template"]}
                        if latest.idea.get("method_template")
                        else {}
                    ),
                },
                cases=latest.cases,
                consent_version=latest.consent_version,
                created_by=owner_subject,
            )
            if current.incubation_mode == "self":
                await self.repo.add_acceptance(
                    self_acceptance(current.id, found.version, self.now())
                )
        return found.version
