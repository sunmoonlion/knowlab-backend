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
