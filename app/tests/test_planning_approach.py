"""Professional constraints must survive both search and independent path review."""

import pytest
from expert_examples import port, tool, version
from test_expert_planning import catalog, draft

from app.domain.method_contract.review import Rejected
from app.domain.planning.approach import (
    Brief,
    Outline,
    Prerequisite,
    Purpose,
    Reviewed,
    propose,
)
from app.domain.planning.catalog import Index
from app.domain.planning.draft import Instruction
from app.domain.planning.graph import check_draft
from app.domain.planning.search import solve


def example():
    final, basis, reading, evidence = map(
        port, ("assessment", "baseline", "reading", "signed")
    )
    naive = tool("instant", final, reading)
    combined = tool("evaluate", final, basis, reading, fee=3)
    calc = tool("independent", basis, evidence)
    fetch = tool("fetch", evidence, reading)
    cat = catalog(naive, combined, calc, fetch)
    d = draft(final).model_copy(
        update=dict(
            goal="判断偏差并解释",
            instructions=(
                Instruction(key="policy", text="先独立计算基线"),
                Instruction(key="option", text="考虑签字凭据", required=False),
            ),
            inputs=(reading, basis),
        )
    )
    b = Brief(
        operation="p1",
        draft=d.fingerprint(),
        vocabulary=cat.vocabulary.fingerprint(),
        templates=(basis, evidence),
        versions=(combined.version, calc.version),
    )
    raw = Outline(
        outputs=(Purpose(key=final.key, why="声明偏差"),),
        requirements=(
            Prerequisite(
                key="compare",
                consumer=final.key,
                why="用于独立判断",
                template=basis.fingerprint(),
                passages=("policy",),
            ),
            Prerequisite(
                key="establish",
                consumer="compare",
                why="核实基线来源",
                template=evidence.fingerprint(),
            ),
        ),
    )
    return d, cat, b, raw


def adopt(d, cat, b, raw):
    p = propose(d, cat.vocabulary, b, b.fingerprint(), raw.model_dump_json().encode())
    return Reviewed(actor=d.author, proposal=p, seen=p.fingerprint(), receipt="user1")


def test_even_an_available_external_input_cannot_replace_required_work():
    d, cat, b, raw = example()
    with pytest.raises(ValueError, match="unreviewed"):
        solve(d, cat)
    r = adopt(d, cat, b, raw)
    solution = solve(d, cat, reviewed=r)
    assert solution.state == "suggested"
    assert [x.method.method for x in solution.changes.procedure] == [
        "evaluate",
        "independent",
        "fetch",
    ]
    assert [x.wave for x in solution.trace if x.event == "selected"] == [1, 2, 3]
    assert any(x.event == "approach_conflict" for x in solution.trace)
    idx = Index(d, cat, reviewed=r)
    check_draft(idx, solution.changes.definition)
    plain = d.model_copy(update={"instructions": ()})
    candidate = solve(plain, cat).changes.definition
    with pytest.raises(Rejected, match="changed_approach"):
        check_draft(idx, candidate)
    restricted = plain.model_copy(update={"excluded": (version("instant"),)})
    weaker = solve(restricted, cat).changes.definition
    with pytest.raises(Rejected, match="missing_business_step"):
        check_draft(idx, weaker)
    assert not solve(d, cat, reviewed=r).questions


def test_only_a_goal_or_exact_professional_choice_and_pending_acceptance():
    original, cat, _, raw = example()
    d = original.model_copy(update={"instructions": (), "checks": ()})
    b = Brief(
        operation="idea",
        draft=d.fingerprint(),
        vocabulary=cat.vocabulary.fingerprint(),
        templates=(),
        versions=(version("evaluate"),),
    )
    idea = Outline(outputs=raw.outputs)
    one = solve(d, cat, reviewed=adopt(d, cat, b, idea))
    assert one.state == "needs_checks"
    assert one.changes.procedure[0].method == version("instant")
    fixed = Outline(
        outputs=(
            Purpose(
                key="assessment", why="必须按指定口径", provider=version("evaluate")
            ),
        )
    )
    manual = solve(d, cat, reviewed=adopt(d, cat, b, fixed))
    assert manual.changes.procedure[0].method == version("evaluate")
    assert manual.changes.definition is None


def test_deep_restrictions_require_a_fresh_host_decision():
    d, cat, b, raw = example()
    r = adopt(d, cat, b, raw)
    for change in (dict(actor="stranger"), dict(seen="a" * 64)):
        with pytest.raises(ValueError, match="wrong_approach"):
            solve(d, cat, reviewed=r.model_copy(update=change))
    with pytest.raises(ValueError, match="changed_proposal"):
        solve(d.model_copy(update={"goal": "另一个目标"}), cat, reviewed=r)
    with pytest.raises(ValueError, match="changed_proposal"):
        solve(
            d,
            cat.model_copy(
                update={
                    "vocabulary": cat.vocabulary.model_copy(update={"revision": "new"})
                }
            ),
            reviewed=r,
        )
    with pytest.raises(ValueError, match="wrong_proposal"):
        propose(d, cat.vocabulary, b, "a" * 64, b"{}")
    with pytest.raises(ValueError):
        propose(d, cat.vocabulary, b, b.fingerprint(), r.model_dump_json().encode())


@pytest.mark.parametrize(
    ("patch", "error"),
    [
        ({"consumer": "establish"}, "orphan_or_cycle"),
        ({"consumer": "unknown"}, "orphan_or_cycle"),
        ({"key": "assessment"}, "duplicate"),
        ({"template": "0" * 64}, "unknown_business_item"),
        ({"passages": ()}, "missing_instruction"),
        ({"passages": ("unseen",)}, "unknown_passage"),
        ({"provider": version("elsewhere")}, "unavailable_version"),
    ],
)
def test_reject_lost_instructions_cycles_and_unsupported_claims(patch, error):
    d, cat, b, raw = example()
    first, last = raw.requirements
    with pytest.raises(ValueError, match=error):
        adopt(
            d,
            cat,
            b,
            raw.model_copy(
                update={"requirements": (first.model_copy(update=patch), last)}
            ),
        )


def test_no_offer_circumvention_after_a_producer_is_excluded():
    d, cat, b, raw = example()
    new = d.model_copy(
        update={
            "excluded": (version("independent"),),
            "inputs": d.inputs[:1],
            "offers": d.inputs[1:],
        }
    )
    r = adopt(new, cat, b.model_copy(update={"draft": new.fingerprint()}), raw)
    outcome = solve(new, cat, reviewed=r)
    assert outcome.state == "waiting"
    assert outcome.questions[0].goal.key == "baseline"
    assert not outcome.changes


def test_order_outline_cannot_be_used_as_an_authored_method():
    d, cat, b, raw = example()
    decision = adopt(d, cat, b.model_copy(update={"order": "a" * 64}), raw)
    with pytest.raises(ValueError, match="wrong_approach_decision"):
        solve(d, cat, reviewed=decision)


def test_required_professional_step_is_used_on_every_reachable_branch():
    from app.domain.method_contract.model import Route, Scalar, Source
    from app.domain.method_contract.review import review
    from app.domain.planning.draft import CaseRule

    d, cat, b, raw = example()
    mode = port("mode").model_copy(
        update={"scalar": Scalar(kind="text", choices=("A", "B"))}
    )
    other = cat.methods[1].model_copy(update={"version": version("other")})
    case = CaseRule(
        output="assessment",
        selector="mode",
        cases=(("A", version("evaluate")), ("B", other.version)),
    )
    current = d.model_copy(update={"inputs": (*d.inputs, mode), "cases": (case,)})
    scope = catalog(*cat.methods, other, extra=(mode,))
    brief = b.model_copy(
        update={
            "draft": current.fingerprint(),
            "vocabulary": scope.vocabulary.fingerprint(),
        }
    )
    consent = adopt(current, scope, brief, raw)
    result = solve(current, scope, reviewed=consent)
    assert result.state == "suggested"
    definition = result.changes.definition
    root = definition.methods[0]
    assert len(root.calls) == 6 and result.demand.local_steps == 3
    # Keep the first path intact and silently replace only the second calculation
    # with the author's initially available field. Ordinary type checks still pass.
    altered = []
    for call in root.calls:
        if call.when.equals == "B":
            if call.method != other.version:
                continue
            bypass = Route(source=Source(port="baseline"))
            call = call.model_copy(
                update={
                    "inputs": tuple(
                        item.model_copy(update={"routes": (bypass,)})
                        if item.target == "baseline"
                        else item
                        for item in call.inputs
                    )
                }
            )
        altered.append(call)
    index = Index(current, scope, reviewed=consent)
    shortcut = index.close(root.model_copy(update={"calls": tuple(altered)}))
    assert review(shortcut).local_steps == 3
    with pytest.raises(Rejected, match="missing_business_step"):
        check_draft(index, shortcut)
