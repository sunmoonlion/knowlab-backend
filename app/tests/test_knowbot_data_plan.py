from app.domain.knowbots.data_plan import plan
from app.domain.knowbots.data_request import DataRequest


def test_output_only_does_not_offer_upload_or_collection() -> None:
    need = DataRequest.model_validate(
        {
            "key": "report",
            "name": "业务汇总",
            "subject": "org:kb-sample",
            "doc_type": "other_table",
            "period": {"kind": "none"},
            "formats": ["csv"],
            "sources": ["output"],
        }
    )
    item = {
        "need_key": need.key,
        "key": {"subject": need.subject, "doc_type": need.doc_type},
        "status": "not_collectable",
        "reason": "source_restricted",
    }
    result = plan({"items": [item]}, [need], supply_enabled=True)
    assert result.confirm == []
    assert len(result.incomplete) == 1
    assert result.incomplete[0].endswith("当前条件下不能补采")


def test_unverified_is_neither_an_offer_nor_a_supply_gap() -> None:
    from app.domain.knowbots.data_plan import item_ref

    need = DataRequest.model_validate(
        dict(
            key="report",
            name="报告",
            subject="org:kb-sample",
            doc_type="other_table",
            period={"kind": "none"},
            formats=["csv"],
        )
    )
    blocked = dict(
        material_id="m",
        version_no=1,
        basis="public",
        sha256="a" * 64,
        finding={"state": "unverified", "reason": "coverage_missing"},
    )
    for status in ("awaiting_reading", "unverified", "ambiguous", "resolved"):
        item = {
            "key": {"doc_type": need.doc_type},
            "need_key": need.key,
            "status": status,
            "chosen": [blocked] if status == "resolved" else [],
            "candidates": [blocked],
        }
        if status in ("awaiting_reading", "unverified"):
            blocked_plan = plan({"items": [item]}, [need], supply_enabled=True)
            assert (
                blocked_plan.problems
                and not blocked_plan.confirm
                and not blocked_plan.pins
            )
        for after in (True, False):
            result = plan(
                {"items": [item]},
                [need],
                picks={item_ref(item): {"material_id": "m", "version_no": 1}},
                supply_enabled=True,
                after_supply=after,
            )
            assert result.problems and not result.pins and not result.confirm
            assert not result.missing
