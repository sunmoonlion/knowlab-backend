"""Absence, malformed returns and missing evidence cannot take an opposite path."""

import pytest

from app.domain.knowbots.formal_method import ValueSlot, VerifiedArtifactGuard
from app.domain.knowbots.formal_method_plan import evaluate_artifact_guard
from app.domain.method_contract.conditions import compare


@pytest.mark.parametrize(
    ("op", "value", "expected", "state"),
    [
        ("eq", 0, 0, "met"),
        ("ne", 0, 0, "unmet"),
        ("ne", 0, 1, "met"),
        ("eq", True, 1, "invalid"),
        ("ne", True, 1, "invalid"),
        ("gt", "3", 0, "invalid"),
        ("lt", float("nan"), 0, "invalid"),
        ("gte", float("-inf"), 1, "invalid"),
        ("lte", True, 3, "invalid"),
        ("gt", 2**60 + 1, 2**60, "met"),
        ("in_set", 9, [1, 9], "met"),
        ("in_set", "9", [1, 9], "invalid"),
        ("in_set", 9, ["9", 9], "invalid"),
        ("eq", {"a": [True]}, {"a": [1]}, "unmet"),
        ("is_present", False, None, "met"),
        ("is_present", None, None, "invalid"),
    ],
)
def test_verified_predicate(op, value, expected, state):
    result = compare(value, op, expected)
    assert result.state == state
    with pytest.raises(TypeError):
        bool(result)
    assert result.inverted().inverted() == result


def test_missing_and_changed_artifacts_do_not_prove_the_opposite():
    g = VerifiedArtifactGuard(
        step="s", output="product", pointer="/field", op="ne", value=1
    )
    pending = evaluate_artifact_guard(g, {})
    assert pending.state == "pending" and pending.inverted() == pending
    for value in ({}, {"product": {}}, {"product": None}, {"product": {"field": "1"}}):
        invalid = evaluate_artifact_guard(g, {"s": value})
        assert invalid.state == "invalid" and invalid.inverted() == invalid
    assert evaluate_artifact_guard(g, {"s": {"product": {"field": 2}}}).state == "met"


def test_only_explicitly_optional_omission_is_false_for_presence():
    slot = ValueSlot.model_validate(
        dict(
            description="批次",
            schema={"type": "string"},
            required=False,
            on_missing="omit",
            meaning={},
        )
    )
    g = VerifiedArtifactGuard(step="s", output="batch", op="is_present")
    outputs = {"batch": slot}
    assert evaluate_artifact_guard(g, {"s": {}}, outputs=outputs).state == "unmet"
    assert evaluate_artifact_guard(g, {"s": {}}, outputs={}).state == "invalid"
    assert (
        evaluate_artifact_guard(g, {"s": {"batch": 123}}, outputs=outputs).state
        == "invalid"
    )
    assert (
        evaluate_artifact_guard(g, {"s": {"batch": "Y"}}, outputs=outputs).state
        == "met"
    )
    assert (
        evaluate_artifact_guard(
            g, {"s": {}}, outputs={"batch": slot.model_copy(update={"required": True})}
        ).state
        == "invalid"
    )
