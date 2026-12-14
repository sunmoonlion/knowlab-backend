"""SlotSourcePolicy, MethodVariantBinding, anti-double-fetch and co-upgrade."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest

from app.application.errors.exceptions import BadRequestError
from app.application.services.formal_methods import FormalMethodService
from app.application.services.method_drafts import (
    BindGapResolutionIn,
    CreateMethodDraftIn,
    CreateMethodVariantIn,
    InjectSharedSupplyIn,
    MethodDraftService,
    PatchMethodDraftIn,
    RebindVariantsIn,
)
from app.domain.knowbots.formal_method import (
    CallerValue,
    ExpectedDeliverableSpec,
    FormalMethodDefinition,
    MethodRef,
    SlotSupplyBinding,
    StepValue,
    SupplyRecipeSpec,
    SupplyTargetPort,
    ValueSlot,
)
from app.domain.knowbots.formal_method_admission import (
    CONTRACT,
    GOVERNANCE_CHECKS,
    FormalExecutionEvidenceRef,
    FormalMethodDraft,
    FormalMethodValidationReceipt,
    FormalMethodValidationResult,
    FreezeFormalMethod,
)
from app.domain.knowbots.formal_method_compiler import (
    FrozenMethod,
    synthesize_variant_draft,
)
from app.domain.knowbots.formal_method_execution import (
    ExecuteFormalMethod,
)
from app.domain.knowbots.formal_method_plan import (
    SlotSourcePolicyError,
    expand_unique_plan,
    verify_plan_source_policies,
)
from app.domain.knowbots.selection import (
    SelectionCandidate,
    annotate_catalog_reachability,
)
from tests.knowbot_fakes import OWNER
from tests.test_formal_method_execution import ExecutionRepository, ExecutionRuntime


def _rows_slot(
    *, policy: dict | None = None, description: str = "标准化报表行"
) -> dict:
    doc = {
        "description": description,
        "schema": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["code", "amount"],
                "additionalProperties": False,
                "properties": {
                    "code": {"type": "string", "minLength": 1},
                    "amount": {"type": "number"},
                },
            },
        },
        "required": True,
        "meaning": {"domain_id": "fin.statement.balance_sheet", "vocab_version": "1"},
        "on_missing": "fail",
    }
    if policy is not None:
        doc["source_policy"] = policy
    return doc


def _receipt_slot(description: str = "勾稽核验回执") -> dict:
    return {
        "description": description,
        "schema": {
            "type": "object",
            "required": ["passed", "detail"],
            "additionalProperties": False,
            "properties": {
                "passed": {"type": "boolean"},
                "detail": {"type": "string"},
                "difference": {"type": "number"},
            },
        },
        "required": True,
        "meaning": {"domain_id": "fin.reconciliation.receipt", "vocab_version": "1"},
        "on_missing": "fail",
    }


def _material_read_tool_doc() -> dict:
    return {
        "contract": "knowlab/formal-method/v1",
        "capability_declaration": {
            "title": "读取受管财报原文",
            "purpose": "按钉版资料标识读取 KnowBase 财报原文",
            "applies_when": ["调用方已选择授权财报资料"],
            "excludes": ["不解析标准化行项目"],
            "promises": {"raw": "返回原文与资料定位"},
        },
        "access_requirements": [
            {
                "requirement_id": "knowbase_read",
                "capability_ref": "knowbase_material",
                "version": "1",
                "operations": ["read_method_input"],
                "required_when": "always",
                "resources": [
                    {
                        "resource_kind": "connector",
                        "resource_role": "material",
                        "values": ["*"],
                    }
                ],
                "data_transfer": {
                    "destination": "https://knowbase.internal",
                    "purpose": "读取用户授权资料",
                    "argument_fields": ["material_id", "version_no"],
                },
            }
        ],
        "procedure": {
            "kind": "direct",
            "implementation": {
                "kind": "service_function",
                "source": "knowbase",
                "version": "1",
                "digest": "sha256:" + "1" * 64,
                "entry": "read_method_input",
                "requirement_ids": ["knowbase_read"],
            },
            "inputs": {
                "material_id": {
                    "description": "受管资料编号",
                    "schema": {"type": "string", "minLength": 1},
                    "required": True,
                    "meaning": {"domain_id": "core.material.id", "vocab_version": "1"},
                    "on_missing": "pause",
                },
                "version_no": {
                    "description": "受管资料版本号",
                    "schema": {"type": "integer", "minimum": 1},
                    "required": True,
                    "meaning": {
                        "domain_id": "core.scalar.number",
                        "vocab_version": "1",
                    },
                    "on_missing": "pause",
                },
            },
            "outputs": {
                "text": {
                    "description": "资料原文",
                    "schema": {"type": "string"},
                    "required": True,
                    "meaning": {"domain_id": "core.scalar.text", "vocab_version": "1"},
                    "on_missing": "fail",
                }
            },
            "instructions": "读取受管资料指定版本全文",
            "stop_conditions": ["返回原文或拒绝越权访问"],
            "human_role": "not_required",
            "ai_role": "not_required",
            "max_model_turns": 0,
        },
        "how_to_validate": [
            {
                "promise_id": "raw",
                "outputs": ["text"],
                "check": "核对返回非空原文",
                "evidence": "KnowBase 资料读取回执",
                "on_failure": "fail",
            }
        ],
        "what_requires_approval": [],
    }


def _standardize_script_doc(*, source_id: str | None = None) -> tuple[dict, dict]:
    sid = source_id or str(uuid4())
    source = {
        "asset_id": None,
        "asset_revision": None,
        "kind": "registered_script",
        "source": sid,
        "version": "1",
        "digest": "sha256:" + "2" * 64,
        "entry": "scripts/standardize_rows.py",
        "license_basis": "author_registered",
    }
    doc = {
        "contract": "knowlab/formal-method/v1",
        "capability_declaration": {
            "title": "财报原文标准化提取",
            "purpose": "将财报原文解析为标准化科目金额行",
            "applies_when": ["输入为受管财报原文"],
            "excludes": ["不补造缺失科目"],
            "promises": {"rows": "返回标准化资产负债表行集合"},
        },
        "access_requirements": [],
        "procedure": {
            "kind": "direct",
            "implementation": {
                "kind": "registered_script",
                "source": sid,
                "version": "1",
                "digest": "sha256:" + "2" * 64,
                "entry": "scripts/standardize_rows.py",
                "requirement_ids": [],
            },
            "inputs": {
                "text": {
                    "description": "财报原文",
                    "schema": {"type": "string"},
                    "required": True,
                    "meaning": {"domain_id": "core.scalar.text", "vocab_version": "1"},
                    "on_missing": "fail",
                }
            },
            "outputs": {"rows": _rows_slot()},
            "instructions": "确定性提取标准化科目行",
            "stop_conditions": ["输出行数组"],
            "human_role": "not_required",
            "ai_role": "not_required",
            "max_model_turns": 0,
        },
        "how_to_validate": [
            {
                "promise_id": "rows",
                "outputs": ["rows"],
                "check": "校验科目代码与数值有限性",
                "evidence": "输入文本与输出行表",
                "on_failure": "fail",
            }
        ],
        "what_requires_approval": [],
    }
    return doc, source


def _q01_tool_doc(
    *,
    policy: dict | None = None,
    conditional_on_rows: bool = False,
    v0_on_rows: bool = False,
    title: str = "资产负债表平表核验 Q01",
    source_id: str | None = None,
) -> tuple[dict, dict]:
    sid = source_id or str(uuid4())
    source = {
        "asset_id": None,
        "asset_revision": None,
        "kind": "registered_script",
        "source": sid,
        "version": "1",
        "digest": "sha256:" + "3" * 64,
        "entry": "scripts/q01_check.py",
        "license_basis": "author_registered",
    }
    decl: dict = {
        "title": title,
        "purpose": "核验资产总计是否等于负债和所有者权益总计",
        "applies_when": ["调用方已提供标准化资产负债表行"],
        "excludes": ["不做重分类调整"],
        "promises": {"receipt": "交付资产负债平表核验回执"},
    }
    if conditional_on_rows:
        decl["conditions"] = {
            "receipt": {
                "when": "当标准化行包含外币折算差额附注时",
                "input_slots": ["rows"],
            }
        }
    rule: dict = {
        "promise_id": "receipt",
        "outputs": ["receipt"],
        "check": "资产减负债及权益绝对差额不超过容差",
        "evidence": "输入行与平表回执",
        "on_failure": "fail",
    }
    if v0_on_rows:
        rule["v0_checks"] = [
            {
                "kind": "numeric_identity",
                "lhs_pointer": "/inputs/rows/0/amount",
                "rhs_pointer": "/outputs/receipt/difference",
                "tolerance": 0.01,
            }
        ]
    doc = {
        "contract": "knowlab/formal-method/v1",
        "capability_declaration": decl,
        "access_requirements": [],
        "procedure": {
            "kind": "direct",
            "implementation": {
                "kind": "registered_script",
                "source": sid,
                "version": "1",
                "digest": "sha256:" + "3" * 64,
                "entry": "scripts/q01_check.py",
                "requirement_ids": [],
            },
            "inputs": {"rows": _rows_slot(policy=policy)},
            "outputs": {"receipt": _receipt_slot()},
            "instructions": "计算资产总计与负债权益合计差额",
            "stop_conditions": ["返回核验回执"],
            "human_role": "not_required",
            "ai_role": "not_required",
            "max_model_turns": 0,
        },
        "how_to_validate": [rule],
        "what_requires_approval": [],
    }
    return doc, source


def _q04_dual_slot_tool_doc(*, policy: dict | None = None) -> tuple[dict, dict]:
    sid = str(uuid4())
    source = {
        "asset_id": None,
        "asset_revision": None,
        "kind": "registered_script",
        "source": sid,
        "version": "1",
        "digest": "sha256:" + "4" * 64,
        "entry": "scripts/q04_continuity.py",
        "license_basis": "author_registered",
    }
    doc = {
        "contract": "knowlab/formal-method/v1",
        "capability_declaration": {
            "title": "期初余额连续性核验 Q04",
            "purpose": "核验本期期初数与上期期末数是否连续一致",
            "applies_when": ["调用方已提供本期与上期标准化报表行"],
            "excludes": ["不含会计政策变更追溯重述推算"],
            "promises": {"receipt": "交付跨期余额连续性核验回执"},
        },
        "access_requirements": [],
        "procedure": {
            "kind": "direct",
            "implementation": {
                "kind": "registered_script",
                "source": sid,
                "version": "1",
                "digest": "sha256:" + "4" * 64,
                "entry": "scripts/q04_continuity.py",
                "requirement_ids": [],
            },
            "inputs": {
                "current_rows": _rows_slot(policy=policy, description="本期报表行"),
                "prior_rows": _rows_slot(policy=policy, description="上期报表行"),
            },
            "outputs": {"receipt": _receipt_slot()},
            "instructions": "逐项比对本期期初与上期期末金额",
            "stop_conditions": ["返回跨期核验回执"],
            "human_role": "not_required",
            "ai_role": "not_required",
            "max_model_turns": 0,
        },
        "how_to_validate": [
            {
                "promise_id": "receipt",
                "outputs": ["receipt"],
                "check": "核对跨期科目差额",
                "evidence": "两期行项目与连续性回执",
                "on_failure": "fail",
            }
        ],
        "what_requires_approval": [],
    }
    return doc, source


async def _execute_and_freeze(
    svc: FormalMethodService,
    runtime: ExecutionRuntime,
    owner: str,
    *,
    method_id: UUID,
    version: int,
    request_id: UUID,
    revision: int,
    output_pointer: str,
    expected_value,
) -> MethodRef:
    run_id = uuid4()
    cmd = ExecuteFormalMethod.model_validate(
        {
            "request_id": str(request_id),
            "revision": revision,
            "run_id": str(run_id),
            "execution": {
                "suite": {
                    "suite_id": str(uuid4()),
                    "version": 1,
                    "cases": [
                        {
                            "case_id": "pos1",
                            "input": {"values": {}},
                            "repetitions": 1,
                            "minimum_passes": 1,
                            "expected": {
                                "outcome": "succeeded",
                                "assertions": [
                                    {
                                        "kind": "equals",
                                        "pointer": output_pointer,
                                        "value": expected_value,
                                    }
                                ],
                            },
                        }
                    ],
                },
                "runner": {
                    "kind": "user",
                    "environment_id": str(uuid4()),
                    "workspace_root": "/allowed",
                },
                "budget": {"limit": "0", "currency": "CNY"},
                "timeout_seconds": 60,
                "max_wait_seconds": 60,
            },
        }
    )
    await svc.execute(owner, str(method_id), cmd)
    submitted = runtime.submitted[run_id]
    suite_ref = submitted.execution.suite.reference()
    defn = submitted.draft.definition
    src = submitted.draft.source
    receipt = FormalMethodValidationReceipt(
        contract=CONTRACT,
        run_id=run_id,
        owner_subject=owner,
        request_id=request_id,
        workdraft_id=submitted.workdraft_id,
        revision=revision,
        method_id=method_id,
        definition_digest=defn.digest(),
        source_digest=src.fingerprint() if src else None,
        dependencies=submitted.dependencies,
        checks=(*sorted(GOVERNANCE_CHECKS), "business"),
        uncovered=(),
        completed_at=datetime.now(UTC),
        execution=FormalExecutionEvidenceRef(
            contract="knowlab/formal-method-execution/v1",
            request_digest=submitted.fingerprint(),
            suite_id=suite_ref.suite_id,
            suite_version=suite_ref.version,
            suite_digest=suite_ref.digest,
            evidence_digest="sha256:" + "d" * 64,
            validated_callers=("host",),
        ),
    )
    admission_res = FormalMethodValidationResult(
        contract=CONTRACT,
        run_id=run_id,
        status="passed",
        receipt=receipt,
        missing_checks=(),
        details=(),
    ).model_dump(mode="json")
    runtime.validation_results[run_id] = admission_res
    runtime.executions[run_id] = {
        "contract": "knowlab/formal-method-execution/v1",
        "run_id": str(run_id),
        "request_id": str(request_id),
        "method_id": str(method_id),
        "request_digest": submitted.fingerprint(),
        "suite": suite_ref.model_dump(mode="json"),
        "status": "passed",
        "admission": admission_res,
        "cases": [
            {
                "case_id": "pos1",
                "repetition": 1,
                "status": "passed",
                "outcome": "succeeded",
                "rejection_code": None,
                "task_id": str(uuid4()),
                "attempt_id": str(uuid4()),
                "call_id": str(uuid4()),
                "assertions": [{"index": 0, "passed": True, "detail": "matched"}],
                "detail": "",
            }
        ],
        "spent": "0",
        "currency": "CNY",
        "actions": [],
    }
    frozen_rec = await svc.freeze(
        owner,
        str(method_id),
        version,
        FreezeFormalMethod(
            request_id=request_id,
            revision=revision,
            run_id=run_id,
            visibility="private",
        ),
    )
    return MethodRef(method_id=method_id, version=version, digest=frozen_rec.digest)


async def _freeze_direct_tool_in_repo(
    repo: ExecutionRepository,
    runtime: ExecutionRuntime,
    owner: str,
    doc: dict,
    source_doc: dict,
    *,
    method_id: UUID | None = None,
    version: int = 1,
) -> MethodRef:
    from tests.studio_fixtures import save_studio_method

    mid = method_id or uuid4()
    if version == 1:
        req = await repo.create_request(
            owner_subject=owner,
            title=doc["capability_declaration"]["title"],
            runtime="knowbench",
            idea={"kind": "method_contract_v2"},
            cases=[],
        )
        view = await save_studio_method(
            repo,
            owner,
            req.id,
            mid,
            0,
            {"definition": doc, "source": source_doc, "allowed_callers": ["host"]},
        )
    else:
        current = await repo.get_method_workdraft(mid)
        assert current is not None and current.request_id is not None
        view = await save_studio_method(
            repo,
            owner,
            current.request_id,
            mid,
            current.revision,
            {"definition": doc, "source": source_doc, "allowed_callers": ["host"]},
        )
    first_out = next(iter(doc["procedure"]["outputs"].keys()))
    sample_val = (
        "sample"
        if doc["procedure"]["outputs"][first_out]["schema"].get("type") == "string"
        else (
            []
            if doc["procedure"]["outputs"][first_out]["schema"].get("type") == "array"
            else {"passed": True, "detail": "ok"}
        )
    )
    svc = FormalMethodService(repo, runtime)
    return await _execute_and_freeze(
        svc,
        runtime,
        owner,
        method_id=mid,
        version=version,
        request_id=UUID(view["request_id"]),
        revision=view["revision"],
        output_pointer=f"/{first_out}",
        expected_value=sample_val,
    )


def test_slot_source_policy_preserves_existing_digest_when_any_or_absent():
    shared_sid = str(uuid4())
    doc_none, _ = _q01_tool_doc(policy=None, source_id=shared_sid)
    doc_any, _ = _q01_tool_doc(policy={"mode": "any"}, source_id=shared_sid)
    def_none = FormalMethodDefinition.model_validate(doc_none)
    def_any = FormalMethodDefinition.model_validate(doc_any)
    assert def_none.digest() == def_any.digest()
    assert "source_policy" not in def_any.document()["procedure"]["inputs"]["rows"]


def test_source_policy_enforces_allowed_producers_and_pinned_material_lineage():
    read_def = FormalMethodDefinition.model_validate(_material_read_tool_doc())
    read_ref = MethodRef(method_id=uuid4(), version=1, digest=read_def.digest())

    std_doc, _ = _standardize_script_doc()
    std_def = FormalMethodDefinition.model_validate(std_doc)
    std_ref_v1 = MethodRef(method_id=uuid4(), version=1, digest=std_def.digest())
    # Producer version v2 keeps same method_id -> Q01 allowed_method_ids stays valid
    # without refreezing Q01!
    std_ref_v2 = MethodRef(
        method_id=std_ref_v1.method_id, version=2, digest=std_def.digest()
    )

    rogue_doc, _ = _standardize_script_doc()
    rogue_def = FormalMethodDefinition.model_validate(rogue_doc)
    rogue_ref = MethodRef(method_id=uuid4(), version=1, digest=rogue_def.digest())

    q01_doc, _ = _q01_tool_doc(
        policy={
            "mode": "pinned_material_lineage",
            "allowed_method_ids": [str(std_ref_v1.method_id)],
        }
    )
    q01_def = FormalMethodDefinition.model_validate(q01_doc)
    q01_ref = MethodRef(method_id=uuid4(), version=1, digest=q01_def.digest())

    # 1. Direct variant is rejected because Q01.rows requires pinned_material_lineage
    with pytest.raises(ValueError, match="cannot synthesize direct variant"):
        synthesize_variant_draft(
            q01_ref, q01_def, variant_kind="direct", label="直接传行"
        )

    # 2. Rogue producer outside allowed_method_ids is rejected
    bad_recipe = SupplyRecipeSpec(
        supply_steps=(
            SlotSupplyBinding(step_id="read_doc", provider=read_ref),
            SlotSupplyBinding(
                step_id="parse_rows",
                provider=rogue_ref,
                inputs={
                    "text": StepValue(source="step", step="read_doc", output="text")
                },
            ),
        ),
        slot_map={"rows": SupplyTargetPort(step_id="parse_rows", output="rows")},
        inlined_chain=True,
    )
    providers = {
        (read_ref.method_id, read_ref.version): FrozenMethod(read_ref, read_def),
        (std_ref_v1.method_id, std_ref_v1.version): FrozenMethod(std_ref_v1, std_def),
        (std_ref_v2.method_id, std_ref_v2.version): FrozenMethod(std_ref_v2, std_def),
        (rogue_ref.method_id, rogue_ref.version): FrozenMethod(rogue_ref, rogue_def),
    }
    with pytest.raises(ValueError, match="outside allowed_method_ids"):
        synthesize_variant_draft(
            q01_ref,
            q01_def,
            variant_kind="supply",
            label="越权取数",
            supply_recipe=bad_recipe,
            resolved_providers=providers,
        )

    # 3. Missing KnowBase material read leaf (passing raw text from caller into
    # parse_rows) is rejected!
    unpinned_recipe = SupplyRecipeSpec(
        supply_steps=(
            SlotSupplyBinding(
                step_id="parse_rows",
                provider=std_ref_v1,
                inputs={"text": CallerValue(source="caller", name="raw_paste")},
            ),
        ),
        slot_map={"rows": SupplyTargetPort(step_id="parse_rows", output="rows")},
        inlined_chain=True,
    )
    with pytest.raises(ValueError, match="lacks pinned KnowBase material lineage"):
        synthesize_variant_draft(
            q01_ref,
            q01_def,
            variant_kind="supply",
            label="粘贴文本伪造取数",
            supply_recipe=unpinned_recipe,
            resolved_providers=providers,
        )

    # 4. Valid 2-step inlined chain (read_doc -> parse_rows v1 AND v2 -> Q01) succeeds
    # with depth == 2!
    for chosen_std_ref in (std_ref_v1, std_ref_v2):
        good_recipe = SupplyRecipeSpec(
            supply_steps=(
                SlotSupplyBinding(step_id="read_doc", provider=read_ref),
                SlotSupplyBinding(
                    step_id="parse_rows",
                    provider=chosen_std_ref,
                    inputs={
                        "text": StepValue(source="step", step="read_doc", output="text")
                    },
                ),
            ),
            slot_map={"rows": SupplyTargetPort(step_id="parse_rows", output="rows")},
            inlined_chain=True,
        )
        synthesized = synthesize_variant_draft(
            q01_ref,
            q01_def,
            variant_kind="supply",
            label="从授权财报取数核验",
            supply_recipe=good_recipe,
            resolved_providers=providers,
            applies_when=("委托人已授权目标年度资产负债表资料",),
            confirm_declaration=True,
        )
        variant_def = synthesized.to_definition()
        all_res = {
            **providers,
            (q01_ref.method_id, q01_ref.version): FrozenMethod(q01_ref, q01_def),
        }
        expanded = expand_unique_plan(uuid4(), variant_def, all_res)
        assert expanded.depth == 2
        assert len(expanded.leaf_nodes) == 3
        verify_plan_source_policies(
            variant_def, expanded, reject_root_constrained_inputs=True
        )
        # Validate FormalMethodDraft wire contract
        wire_draft = FormalMethodDraft(
            definition=variant_def,
            source=None,
            allowed_callers=("host",),
            variant=synthesized.variant,
        )
        assert wire_draft.variant is not None
        assert wire_draft.variant.variant_of == q01_ref


def test_consumer_plan_rejects_passthrough_constrained_root_slot():
    q01_doc, _ = _q01_tool_doc(policy={"mode": "verified_step"})
    q01_def = FormalMethodDefinition.model_validate(q01_doc)
    q01_ref = MethodRef(method_id=uuid4(), version=1, digest=q01_def.digest())

    # Intermediate orchestration preserves source_policy on its caller slot (compiles
    # as sub-expert),
    # but MUST be rejected when invoked directly as a root ConsumerPlan!
    wrapper_doc = {
        "contract": "knowlab/formal-method/v1",
        "capability_declaration": q01_doc["capability_declaration"],
        "access_requirements": [],
        "procedure": {
            "kind": "orchestration",
            "instructions": "Passthrough wrapper",
            "steps": [
                {
                    "id": "s1",
                    "candidates": [q01_ref.model_dump(mode="json")],
                    "select_when": "always",
                    "required_when": "always",
                    "always_required": True,
                    "depends_on": [],
                    "inputs": {
                        "rows": {
                            "slot": _rows_slot(policy={"mode": "verified_step"}),
                            "binding": {"source": "caller", "name": "rows"},
                        }
                    },
                    "outputs": {"receipt": _receipt_slot()},
                    "on_failure": "fail",
                }
            ],
            "exports": {
                "receipt": {"step": "s1", "output": "receipt", "always_present": True}
            },
            "max_depth": 2,
            "max_expansions": 10,
            "max_steps": 10,
            "max_replans": 0,
        },
        "how_to_validate": q01_doc["how_to_validate"],
        "what_requires_approval": [],
    }
    wrapper_def = FormalMethodDefinition.model_validate(wrapper_doc)
    res = {(q01_ref.method_id, q01_ref.version): FrozenMethod(q01_ref, q01_def)}
    expanded = expand_unique_plan(uuid4(), wrapper_def, res)
    with pytest.raises(SlotSourcePolicyError) as exc_info:
        verify_plan_source_policies(
            wrapper_def, expanded, reject_root_constrained_inputs=True
        )
    assert exc_info.value.slot == "rows"
    assert exc_info.value.mode == "verified_step"


def test_dual_slot_q04_supply_and_internalized_unconfirmed_paths():
    read_def = FormalMethodDefinition.model_validate(_material_read_tool_doc())
    read_ref = MethodRef(method_id=uuid4(), version=1, digest=read_def.digest())
    std_doc, _ = _standardize_script_doc()
    std_def = FormalMethodDefinition.model_validate(std_doc)
    std_ref = MethodRef(method_id=uuid4(), version=1, digest=std_def.digest())
    providers = {
        (read_ref.method_id, read_ref.version): FrozenMethod(read_ref, read_def),
        (std_ref.method_id, std_ref.version): FrozenMethod(std_ref, std_def),
    }

    # 1. Dual-slot Q04 (two KnowBase reports -> current_rows & prior_rows)
    q04_doc, _ = _q04_dual_slot_tool_doc(policy={"mode": "pinned_material_lineage"})
    q04_def = FormalMethodDefinition.model_validate(q04_doc)
    q04_ref = MethodRef(method_id=uuid4(), version=1, digest=q04_def.digest())
    q04_recipe = SupplyRecipeSpec(
        supply_steps=(
            SlotSupplyBinding(
                step_id="read_cur",
                provider=read_ref,
                inputs={
                    "material_id": CallerValue(
                        source="caller", name="current_material_id"
                    ),
                    "version_no": CallerValue(
                        source="caller", name="current_version_no"
                    ),
                },
            ),
            SlotSupplyBinding(
                step_id="parse_cur",
                provider=std_ref,
                inputs={
                    "text": StepValue(source="step", step="read_cur", output="text")
                },
            ),
            SlotSupplyBinding(
                step_id="read_pri",
                provider=read_ref,
                inputs={
                    "material_id": CallerValue(
                        source="caller", name="prior_material_id"
                    ),
                    "version_no": CallerValue(source="caller", name="prior_version_no"),
                },
            ),
            SlotSupplyBinding(
                step_id="parse_pri",
                provider=std_ref,
                inputs={
                    "text": StepValue(source="step", step="read_pri", output="text")
                },
            ),
        ),
        slot_map={
            "current_rows": SupplyTargetPort(step_id="parse_cur", output="rows"),
            "prior_rows": SupplyTargetPort(step_id="parse_pri", output="rows"),
        },
        inlined_chain=True,
    )
    q04_draft = synthesize_variant_draft(
        q04_ref,
        q04_def,
        variant_kind="supply",
        label="双期财报自动取数核验",
        supply_recipe=q04_recipe,
        resolved_providers=providers,
        applies_when=("委托人已授权本期与上期两份年度财报资料",),
        confirm_declaration=True,
    )
    q04_v_def = q04_draft.to_definition()
    pub_inputs = set(q04_v_def.interfaces()["inputs"].keys())
    assert pub_inputs == {
        "current_material_id",
        "current_version_no",
        "prior_material_id",
        "prior_version_no",
    }

    # 2. Internalized PromiseCondition & V0CheckSpec MUST enter unconfirmed_paths
    # (Opus Fix #4)
    q01_cond_doc, _ = _q01_tool_doc(conditional_on_rows=True, v0_on_rows=True)
    q01_cond_def = FormalMethodDefinition.model_validate(q01_cond_doc)
    q01_cond_ref = MethodRef(method_id=uuid4(), version=1, digest=q01_cond_def.digest())
    single_recipe = SupplyRecipeSpec(
        supply_steps=(
            SlotSupplyBinding(step_id="read_doc", provider=read_ref),
            SlotSupplyBinding(
                step_id="parse_rows",
                provider=std_ref,
                inputs={
                    "text": StepValue(source="step", step="read_doc", output="text")
                },
            ),
        ),
        slot_map={"rows": SupplyTargetPort(step_id="parse_rows", output="rows")},
        inlined_chain=True,
    )
    unconfirmed_draft = synthesize_variant_draft(
        q01_cond_ref,
        q01_cond_def,
        variant_kind="supply",
        label="从财报取数",
        supply_recipe=single_recipe,
        resolved_providers=providers,
    )
    assert set(unconfirmed_draft.unconfirmed_paths) == {
        "capability.applies_when/0",
        "capability.promises/receipt",
        "validation.rules/receipt",
    }
    with pytest.raises(ValueError, match="Unconfirmed suggestions remain"):
        unconfirmed_draft.to_definition()


@pytest.mark.asyncio
async def test_end_to_end_variant_lifecycle_anti_double_fetch_rebind_and_colisting():
    repo = ExecutionRepository()
    runtime = ExecutionRuntime()
    draft_svc = MethodDraftService(repo)

    class FakeMarket:
        def __init__(self):
            self.submissions = []

        async def formal_self_listing(self, doc):
            self.submissions.append(doc)
            return {
                "listing_id": str(uuid4()),
                "scope": "self",
                "reference": doc["reference"],
                "status": "listed",
                "variants": [
                    {
                        "listing_id": str(uuid4()),
                        "reference": v["reference"],
                        "status": "listed",
                    }
                    for v in doc.get("variants", ())
                ],
            }

    market = FakeMarket()
    formal_svc = FormalMethodService(repo, runtime, market)

    # Freeze read_method_input, standardize_rows, and Q01 v1
    read_doc = _material_read_tool_doc()
    read_source = {
        "asset_id": None,
        "asset_revision": None,
        "kind": "service_function",
        "source": "knowbase",
        "version": "1",
        "digest": "sha256:" + "1" * 64,
        "entry": "read_method_input",
        "license_basis": "platform_service_function",
    }
    read_ref = await _freeze_direct_tool_in_repo(
        repo, runtime, OWNER, read_doc, read_source
    )
    std_doc, std_src = _standardize_script_doc()
    std_ref = await _freeze_direct_tool_in_repo(repo, runtime, OWNER, std_doc, std_src)
    q01_doc, q01_src = _q01_tool_doc()
    q01_ref = await _freeze_direct_tool_in_repo(repo, runtime, OWNER, q01_doc, q01_src)

    # Create a supply variant draft for Q01 v1 via service
    supply_recipe = SupplyRecipeSpec(
        supply_steps=(
            SlotSupplyBinding(step_id="read_doc", provider=read_ref),
            SlotSupplyBinding(
                step_id="parse_rows",
                provider=std_ref,
                inputs={
                    "text": StepValue(source="step", step="read_doc", output="text")
                },
            ),
        ),
        slot_map={"rows": SupplyTargetPort(step_id="parse_rows", output="rows")},
        inlined_chain=True,
    )
    created_variant = await draft_svc.create_variant(
        OWNER,
        str(q01_ref.method_id),
        CreateMethodVariantIn(
            parent_version=1,
            variant_kind="supply",
            label="从授权财报自动取数",
            supply_recipe=supply_recipe,
        ),
        formal_methods=formal_svc,
    )
    assert created_variant["provenance_verified"] is True
    assert created_variant["draft_contract"]["unconfirmed_paths"] == [
        "capability.applies_when/0"
    ]
    assert created_variant["formal_method"] is None  # Blocked until author confirms!

    # Top-level draft list folds child variant under parent Q01 draft
    top_drafts = await draft_svc.list_drafts(OWNER)
    assert all(d["method_id"] != created_variant["method_id"] for d in top_drafts)
    q01_draft_entry = next(
        d for d in top_drafts if d["method_id"] == str(q01_ref.method_id)
    )
    assert len(q01_draft_entry["variant_drafts"]) == 1

    # Author confirms applies_when with truthful raw-report precondition
    vmid = UUID(created_variant["method_id"])
    confirmed = await draft_svc.patch(
        OWNER,
        str(vmid),
        PatchMethodDraftIn(
            revision=created_variant["revision"],
            elements={"applies_when": ["委托人已提供目标公司年度财报受管资料"]},
            confirm_paths=("capability.applies_when/0",),
        ),
    )
    assert confirmed["projection"]["ready_to_freeze"] is True
    assert confirmed["formal_method"] is not None
    assert confirmed["formal_method"]["variant"]["variant_of"] == q01_ref.model_dump(
        mode="json"
    )

    # Attach runtime anchor & freeze the supply variant v1
    anchor_req = await draft_svc.ensure_runtime_anchor(OWNER, str(vmid))
    calls_before = len(runtime.registration_calls)
    variant_ref = await _execute_and_freeze(
        formal_svc,
        runtime,
        OWNER,
        method_id=vmid,
        version=1,
        request_id=anchor_req.id,
        revision=confirmed["revision"],
        output_pointer="/receipt",
        expected_value={"passed": True, "detail": "ok"},
    )
    assert len(runtime.registration_calls) == calls_before + 1
    registered_v1 = runtime.registration_calls[-1]
    assert registered_v1.draft.variant is not None
    assert registered_v1.draft.variant.variant_of == q01_ref

    # Anti-nesting & Anti-double-fetch checks!
    # (a) Cannot spawn a nested variant from variant_ref
    with pytest.raises(BadRequestError) as exc_nest:
        await draft_svc.create_variant(
            OWNER,
            str(vmid),
            CreateMethodVariantIn(
                parent_version=1, variant_kind="direct", label="套娃形态"
            ),
            formal_methods=formal_svc,
        )
    assert exc_nest.value.code == "formal_variant_step_forbidden"

    # (b) Composite expert M02 cannot reference variant_ref in step candidates or gap
    # bind!
    m02 = await draft_svc.create(
        OWNER,
        CreateMethodDraftIn(
            archetype="S1",
            method_kind="expert",
            title="报表勾稽核验专家 M02",
            purpose="综合核验四表勾稽关系",
            applies_when=("委托人已授权年度财报资料",),
            excludes=("不预测股价",),
        ),
    )
    m02_id = m02["method_id"]
    q02_doc, q02_src = _q01_tool_doc(title="利润表勾稽核验 Q02")
    q02_ref = await _freeze_direct_tool_in_repo(repo, runtime, OWNER, q02_doc, q02_src)
    m02_proc = {
        "kind": "orchestration",
        "instructions": "先核验 Q01 与 Q02",
        "steps": [
            {
                "id": "q01",
                "candidates": [q01_ref.model_dump(mode="json")],
                "select_when": "always",
                "required_when": "always",
                "always_required": True,
                "depends_on": [],
                "inputs": {
                    "rows": {
                        "slot": _rows_slot(),
                        "binding": {"source": "caller", "name": "rows"},
                    }
                },
                "outputs": {"receipt": _receipt_slot()},
                "on_failure": "fail",
            },
            {
                "id": "q02",
                "candidates": [q02_ref.model_dump(mode="json")],
                "select_when": "always",
                "required_when": "always",
                "always_required": True,
                "depends_on": [],
                "inputs": {
                    "rows": {
                        "slot": _rows_slot(),
                        "binding": {"source": "caller", "name": "rows"},
                    }
                },
                "outputs": {"receipt": _receipt_slot()},
                "on_failure": "fail",
            },
        ],
        "exports": {
            "primary_receipt": {
                "step": "q01",
                "output": "receipt",
                "always_present": True,
            }
        },
        "max_depth": 4,
        "max_expansions": 32,
        "max_steps": 16,
        "max_replans": 0,
    }
    m02 = await draft_svc.patch(
        OWNER,
        m02_id,
        PatchMethodDraftIn(
            revision=m02["revision"],
            elements={
                "procedure": m02_proc,
                "expected_deliverables": [
                    ExpectedDeliverableSpec(
                        promise_id="primary_receipt",
                        summary="交付平表回执",
                        expected_domain_id="fin.reconciliation.receipt",
                        expected_schema=_receipt_slot()["schema"],
                    ).model_dump(mode="json")
                ],
            },
            confirm_paths=(
                "capability.promises/primary_receipt",
                "validation.rules/primary_receipt",
            ),
        ),
    )
    with pytest.raises(BadRequestError) as exc_bind:
        await draft_svc.bind_gap_resolution(
            OWNER,
            m02_id,
            BindGapResolutionIn(
                revision=m02["revision"],
                step_id="q01",
                child_reference=variant_ref,
            ),
        )
    assert exc_bind.value.code == "formal_variant_step_forbidden"

    # (c) Shared supply injection into M02 inserts ONE shared upstream supply chain
    # for BOTH q01 & q02!
    m02_shared = await draft_svc.inject_shared_supply(
        OWNER,
        m02_id,
        InjectSharedSupplyIn(
            revision=m02["revision"],
            target_step_ids=("q01", "q02"),
            source_variant_ref=variant_ref,
        ),
        formal_methods=formal_svc,
    )
    steps_after = m02_shared["draft_contract"]["procedure"]["steps"]
    assert [s["id"] for s in steps_after] == ["read_doc", "parse_rows", "q01", "q02"]
    assert steps_after[2]["inputs"]["rows"]["binding"] == {
        "source": "step",
        "step": "parse_rows",
        "output": "rows",
    }
    assert steps_after[3]["inputs"]["rows"]["binding"] == {
        "source": "step",
        "step": "parse_rows",
        "output": "rows",
    }
    # Re-injecting is idempotent (reuses existing read_doc + parse_rows without
    # duplicating!)
    m02_shared_again = await draft_svc.inject_shared_supply(
        OWNER,
        m02_id,
        InjectSharedSupplyIn(
            revision=m02_shared["revision"],
            target_step_ids=("q01", "q02"),
            source_variant_ref=variant_ref,
        ),
        formal_methods=formal_svc,
    )
    assert [
        s["id"] for s in m02_shared_again["draft_contract"]["procedure"]["steps"]
    ] == ["read_doc", "parse_rows", "q01", "q02"]

    # (d) Cross-author private provider is rejected with supply_provider_unauthorized
    with pytest.raises(BadRequestError) as exc_unauth:
        await draft_svc._resolve_supply_providers(
            "other-author",
            [supply_recipe],
            formal_methods=None,
        )
    assert exc_unauth.value.code == "supply_provider_unauthorized"

    # (e) Self-listing Q01 v1 atomically co-submits Q01 v1 + its frozen supply variant
    # and populates intake_modes!
    async def fake_self_review(_rt, req_owner, ref_doc):
        rec = repo.method_versions[(UUID(ref_doc["method_id"]), ref_doc["version"])]
        run_id = rec.provenance["validation"]["run_id"]
        return {
            "owner_subject": req_owner,
            "reference": ref_doc,
            "run_id": run_id,
            "samples": [{"steps": [{"artifact": {"receipt": {"passed": True}}}]}],
        }

    runtime.formal_self_review = fake_self_review
    listed = await formal_svc.list_for_self(OWNER, q01_ref)
    assert listed["status"] == "listed"
    assert len(market.submissions) == 1
    sent_doc = market.submissions[0]
    assert len(sent_doc["variants"]) == 1
    assert sent_doc["variants"][0]["reference"] == variant_ref.model_dump(mode="json")
    assert len(sent_doc["public_contract"]["intake_modes"]) == 1
    assert (
        sent_doc["public_contract"]["intake_modes"][0]["label"] == "从授权财报自动取数"
    )

    # (f) Upgrade Q01 to v2 and co-rebind variants!
    q01_v2_doc, _ = _q01_tool_doc(
        title="资产负债表平表核验 Q01",
        source_id=q01_src["source"],
    )
    q01_v2_doc["procedure"]["instructions"] = (
        "计算资产总计与负债权益合计差额（v2 精度增强）"
    )
    q01_v2_ref = await _freeze_direct_tool_in_repo(
        repo,
        runtime,
        OWNER,
        q01_v2_doc,
        q01_src,
        method_id=q01_ref.method_id,
        version=2,
    )
    rebound_res = await draft_svc.rebind_variants(
        OWNER,
        str(q01_ref.method_id),
        2,
        RebindVariantsIn(from_version=1),
        formal_methods=formal_svc,
    )
    assert len(rebound_res["rebound"]) == 1
    assert rebound_res["skipped"] == []
    rebound_item = rebound_res["rebound"][0]
    assert rebound_item["next_version"] == 2
    assert rebound_item["projection"]["ready_to_freeze"] is True
    assert rebound_item["variant"]["variant_of"] == q01_v2_ref.model_dump(mode="json")
    assert rebound_item["draft_contract"]["applies_when"] == [
        "委托人已提供目标公司年度财报受管资料"
    ]


def test_two_hop_reachability_ranks_supply_chain_producers():
    read_def = FormalMethodDefinition.model_validate(_material_read_tool_doc())
    read_ref = MethodRef(method_id=uuid4(), version=1, digest=read_def.digest())
    std_doc, _ = _standardize_script_doc()
    std_def = FormalMethodDefinition.model_validate(std_doc)
    std_ref = MethodRef(method_id=uuid4(), version=1, digest=std_def.digest())
    q01_doc, _ = _q01_tool_doc(
        policy={
            "mode": "pinned_material_lineage",
            "allowed_method_ids": [str(std_ref.method_id)],
        }
    )
    q01_def = FormalMethodDefinition.model_validate(q01_doc)
    q01_ref = MethodRef(method_id=uuid4(), version=1, digest=q01_def.digest())

    def to_cand(ref: MethodRef, defn: FormalMethodDefinition) -> SelectionCandidate:
        iface = defn.interfaces()
        return SelectionCandidate(
            scope="owned",
            reference=ref,
            declaration=defn.capability_declaration,
            inputs={
                k: ValueSlot.model_validate(v["slot"])
                for k, v in iface["inputs"].items()
            },
            outputs={
                k: ValueSlot.model_validate(v["slot"])
                for k, v in iface["outputs"].items()
            },
        )

    methods = {
        "noise_1": SelectionCandidate(
            scope="owned",
            reference=MethodRef(
                method_id=uuid4(), version=1, digest="sha256:" + "9" * 64
            ),
            declaration=q01_def.capability_declaration,
            inputs={},
            outputs={
                "out": ValueSlot.model_validate(
                    {
                        "description": "无关输出",
                        "schema": {"type": "string"},
                        "required": True,
                        "meaning": {"domain_id": "core.document.cited_markdown"},
                        "on_missing": "fail",
                    }
                )
            },
        ),
        "read_doc": to_cand(read_ref, read_def),
        "parse_rows": to_cand(std_ref, std_def),
        "q01": to_cand(q01_ref, q01_def),
    }
    annotated, ranked = annotate_catalog_reachability(
        methods, ("fin.reconciliation.receipt",)
    )
    assert annotated["q01"].reachability == "direct_deliverable"
    assert annotated["parse_rows"].reachability == "upstream_producer"
    assert annotated["read_doc"].reachability == "upstream_producer"
    assert annotated["noise_1"].reachability == "available"
    assert ranked[:3] == ["q01", "parse_rows", "read_doc"]


@pytest.mark.asyncio
async def test_allow_private_internal_leaf_accepts_private_governance_receipt():
    from dataclasses import replace

    from app.application.services.formal_methods import _allow_private_internal_leaf
    from app.domain.knowbots.formal_method_admission import GOVERNANCE_CHECKS

    repo = ExecutionRepository()
    runtime = ExecutionRuntime()
    std_doc, std_src = _standardize_script_doc()
    std_ref = await _freeze_direct_tool_in_repo(repo, runtime, OWNER, std_doc, std_src)
    frozen_rec = await repo.method_version(std_ref.method_id, std_ref.version)
    assert frozen_rec is not None
    assert _allow_private_internal_leaf(frozen_rec) is True

    # Real KnowBench private receipts pass GOVERNANCE_CHECKS and record business_scope
    # in uncovered
    real_prov = {
        **frozen_rec.provenance,
        "validation": {
            **frozen_rec.provenance["validation"],
            "checks": sorted(GOVERNANCE_CHECKS),
            "uncovered": [
                {
                    "scenario": "business_scope",
                    "reason": "Private validation omits public business review",
                    "scope": "public",
                }
            ],
        },
    }
    assert (
        _allow_private_internal_leaf(replace(frozen_rec, provenance=real_prov)) is True
    )

    # Missing a governance check must still be rejected
    incomplete_prov = {
        **real_prov,
        "validation": {
            **real_prov["validation"],
            "checks": sorted(GOVERNANCE_CHECKS - {"outcome"}),
        },
    }
    assert (
        _allow_private_internal_leaf(replace(frozen_rec, provenance=incomplete_prov))
        is False
    )
