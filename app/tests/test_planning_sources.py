"""An approved meaning does not choose a company, a device or a reading."""

import pytest
from expert_examples import checks, port, tool
from pydantic import ValidationError
from test_expert_planning import catalog, draft

from app.domain.method_contract.model import Source
from app.domain.method_contract.review import review
from app.domain.planning.search import solve
from app.domain.planning.sources import Comparison, EquivalenceEvidence, SourceDecision


def proof(
    req: Comparison,
    receipt: str = "verified",
    *,
    cost: int = 0,
    reliability: int = 90,
    support: int = 70,
) -> SourceDecision:
    return SourceDecision(
        request=req,
        seen=req.fingerprint(),
        receipt=receipt,
        equivalent=tuple(
            EquivalenceEvidence(
                source=option.source,
                basis=f"exam-{i}",
                additional_cost=cost if not i else 0,
                reliability=reliability if not i else 90,
                support=support if not i else 70,
            )
            for i, option in enumerate(req.alternatives)
        ),
    )


@pytest.mark.parametrize("origin", ["input", "offer"])
def test_business_difference_keeps_both_choices_until_author_decides(origin):
    x, y = port("company"), port("report")
    external = tuple(port(k, "company") for k in ("issuer", "peer"))
    d = draft(y).model_copy(update={origin + "s": external})
    cat = catalog(tool("review", y, x))
    before = solve(d, cat)
    assert before.state == "waiting" and not before.changes
    (entry,) = before.comparisons
    req = entry.request
    assert req.origin == origin and not entry.selected
    answer = SourceDecision(
        request=req,
        seen=req.fingerprint(),
        fixed=Source(port="peer"),
        receipt="use-peer",
    )
    result = solve(d, cat, source_decisions=(answer,))
    assert result.state == "suggested" and result.changes
    assert result.changes.procedure[0].inputs[0].routes[0].source == Source(port="peer")
    assert result.changes.added_inputs == (("peer",) if origin == "offer" else ())
    assert result.comparisons[0].reason == "fixed"
    with pytest.raises(ValueError, match="stale_source"):
        solve(
            d.model_copy(update={"goal": "new goal"}), cat, source_decisions=(answer,)
        )
    with pytest.raises(ValueError, match="stale_source"):
        solve(d, cat.model_copy(update={"revision": "v2"}), source_decisions=(answer,))
    with pytest.raises(ValidationError, match="invalid_fixed"):
        SourceDecision(
            request=req,
            seen=req.fingerprint(),
            fixed=Source(port="elsewhere"),
            receipt="other",
        )
    with pytest.raises(ValidationError, match="source_decision_revision"):
        SourceDecision(
            request=req, seen="0" * 64, fixed=Source(port="issuer"), receipt="tampered"
        )


def test_scoped_equivalence_must_cover_every_alternative_and_each_consumer():
    x, y, z = map(port, ("sensor", "test", "schedule"))
    d = draft(y, z).model_copy(
        update={"inputs": (port("reserve", "sensor"), port("main", "sensor"))}
    )
    cat = catalog(tool("check", y, x), tool("arrange", z, x))
    pending = solve(d, cat)
    one, two = (c.request for c in pending.comparisons)
    answer = proof(one)
    incomplete = solve(d, cat, source_decisions=(answer,))
    assert incomplete.state == "waiting" and not incomplete.changes
    assert [c.selected for c in incomplete.comparisons] == [Source(port="main"), None]
    with pytest.raises(ValidationError, match="incomplete_source_proof"):
        SourceDecision(
            request=one,
            seen=one.fingerprint(),
            receipt="partial",
            equivalent=answer.equivalent[:1],
        )
    with pytest.raises(ValueError, match="conflicting_source_decision"):
        solve(d, cat, source_decisions=(answer, proof(two)))
    with pytest.raises(ValueError, match="conflicting_source_decision"):
        solve(d, cat, source_decisions=(answer, proof(one, "replacement", cost=1)))
    for change in ({"cost": 1}, {"reliability": 85}, {"support": 60}):
        outcome = solve(
            d, cat, source_decisions=(answer, proof(two, "second", **change))
        )
        assert outcome.changes and outcome.changes.definition
        assert [c.selected for c in outcome.comparisons] == [
            Source(port="main"),
            Source(port="reserve"),
        ]
        assert all(c.reason == "equivalent" for c in outcome.comparisons)
        assert review(outcome.changes.definition).size.leaves == 2


def test_two_reusable_sources_cannot_be_silently_replaced_by_a_third_call():
    x, y, z, r = map(port, ("temperature", "first", "last", "certificate"))

    def reader(name, extra):
        outputs = (x, extra)
        return tool(name, x, reuse=True).model_copy(
            update={"outputs": outputs, "checks": checks(*outputs)}
        )

    cat = catalog(reader("west", y), reader("east", z), tool("finish", r, x))
    for requested in ((y, z, r), (z, y, r)):
        d = draft(*requested)
        pending = solve(d, cat)
        assert pending.state == "waiting" and not pending.changes
        (entry,) = pending.comparisons
        assert entry.request.origin == "reuse"
        result = solve(d, cat, source_decisions=(proof(entry.request),))
        assert result.changes and result.changes.definition
        assert review(result.changes.definition).size.leaves == 3
        calls = {c.key: c for c in result.changes.procedure}
        actual = next(c for c in calls.values() if c.method.method == "finish")
        step = actual.inputs[0].routes[0].source.step
        assert step and calls[step].method.method == "east"


def test_same_version_and_same_inputs_are_a_single_reusable_provider():
    x, y, z, r = map(port, ("reading", "first", "last", "certificate"))
    outputs = (x, y, z)
    reader = tool("read", x, reuse=True).model_copy(
        update={"outputs": outputs, "checks": checks(*outputs)}
    )
    result = solve(draft(y, z, r), catalog(reader, tool("finish", r, x)))
    assert result.changes and result.changes.definition and not result.comparisons
    assert review(result.changes.definition).size.leaves == 2


def test_truncated_comparison_cannot_approve_one_or_trigger_new_work():
    from app.domain.planning.search import Budget

    x, y = port("device"), port("certificate")
    d = draft(y).model_copy(update={"inputs": (x, port("backup", "device"))})
    outcome = solve(d, catalog(tool("inspect", y, x)), budget=Budget(source_checks=1))
    assert outcome.state == "limited" and outcome.gaps[0].reason == "source_limit"
    assert not outcome.changes and not outcome.questions and not outcome.comparisons
