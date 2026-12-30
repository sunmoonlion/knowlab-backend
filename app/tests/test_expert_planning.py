from itertools import permutations

import pytest
from expert_examples import capacity, checks, port, term, tool, version, vocabulary
from planning_permits import grants

from app.domain.method_contract.model import (
    Agreement,
    Batch,
    Column,
    Facet,
    Limits,
    Meaning,
    Method,
    Port,
    Scalar,
)
from app.domain.method_contract.review import Rejected, review
from app.domain.planning.catalog import Boundary, Catalog, Index
from app.domain.planning.decisions import Decision, Part, Proposal, propose
from app.domain.planning.draft import (
    CaseRule,
    Draft,
    FormRequest,
    SlotRequest,
    Suggestion,
    Suggestions,
    preview,
)
from app.domain.planning.graph import check_draft
from app.domain.planning.search import Budget, solve


def catalog(*methods: Method, extra: tuple[Port, ...] = ()) -> Catalog:
    return Catalog(
        checked_at=10,
        revision="v1",
        methods=methods,
        capacity=capacity(*methods),
        complete=True,
        vocabulary=vocabulary(*methods, extra=extra),
        grants=grants(*methods),
    )


def draft(*outputs: Port) -> Draft:
    return Draft(
        author="writer",
        composition="personal",
        version=version("owner"),
        goal="核对每件商品的签收明细和出处",
        purpose="research",
        outputs=outputs,
        checks=checks(*outputs),
        limits=Limits(currency="CNY", cost=100),
    )


def test_breadth_first_and_no_actual_or_speculative_inputs():
    report, table, rule, dept, doc = map(
        port, ("report", "table", "rule", "dept", "doc")
    )
    d = draft(report).model_copy(update={"inputs": (dept,)})
    a = tool("A", report, table, rule)
    methods = (
        a,
        tool("D", table, dept, doc),
        tool("K", rule),
        tool("source", doc, dept),
    )
    results = set()
    for order in permutations(methods):
        result = solve(d, catalog(*order))
        assert [(t.wave, t.target) for t in result.trace if t.event == "inspect"] == [
            (1, "report"),
            (2, "table"),
            (2, "rule"),
            (3, "doc"),
        ]
        assert (
            result.state == "suggested" and result.changes and result.changes.definition
        )
        handoff = result.changes.definition
        results.add(handoff.methods[0].fingerprint())
        assert handoff.methods[0].inputs == (dept,)
        assert [
            i.routes[0].source.step for i in handoff.methods[0].calls[0].inputs
        ] == ["s0.1", "s0.0"]
    assert len(results) == 1


def test_only_granted_exhausted_catalog_and_resource_boundaries():
    out, needed = port("report"), port("facts")
    private = tool("private", out)
    public = tool("public", out, needed)
    cat = catalog(public, private).model_copy(
        update={"grants": grants(public), "complete": False}
    )
    d = draft(out)
    r = solve(d, cat)
    assert r.state == "waiting" and r.gaps[0].reason == "incomplete"
    assert "private" not in r.model_dump_json()
    assert solve(d, cat, budget=Budget(waves=1)).state == "limited"
    offered = d.model_copy(update={"offers": (needed,)})
    assert not solve(offered, cat).changes
    complete = cat.model_copy(update={"complete": True})
    r = solve(offered, complete)
    assert r.changes and r.changes.added_inputs == ("facts",)
    assert (
        solve(d.model_copy(update={"ceiling": ()}), complete).gaps[0].reason
        == "restricted"
    )


def test_failed_necessary_input_prunes_only_exclusive_sibling():
    target, second, x, y, z = map(port, ("target", "second", "x", "y", "z"))
    a, b = tool("a", target, x, y), tool("b", target, z)
    methods = catalog(
        a, b, tool("shared", y), tool("independent", second, y), tool("alt", z)
    )
    result = solve(draft(target, second), methods)
    assert result.state == "suggested"
    assert [(t.wave, t.target) for t in result.trace if t.event == "inspect"] == [
        (1, "target"),
        (1, "second"),
        (2, "x"),
        (2, "y"),
        (3, "target"),
        (4, "z"),
    ]
    assert [(t.wave, t.target) for t in result.trace if t.event == "pruned"] == [
        (2, "y")
    ]
    assert result.changes and result.changes.definition
    assert a not in result.changes.definition.methods
    assert not result.questions
    assert result.scans == 5


def test_two_failures_same_wave_must_preserve_both_retries():
    a, b, x, y = map(port, ("a", "b", "x", "y"))
    cat = catalog(
        tool("a0", a, x), tool("a1", a, fee=2), tool("b0", b, y), tool("b1", b, fee=2)
    )
    result = solve(draft(a, b), cat)
    assert result.state == "suggested"
    assert [t.target for t in result.trace if t.event == "backtrack"] == ["a", "b"]


def test_read_sharing_requires_explicit_permission():
    a, b, x = port("a"), port("b"), port("x")
    for permit in (False, True):
        cat = catalog(tool("a", a, x), tool("b", b, x), tool("read", x, reuse=permit))
        r = solve(draft(a, b), cat)
        assert r.scans == 3
        assert r.changes and r.changes.definition
        assert review(r.changes.definition).size.leaves == (3 if permit else 4)


def test_directional_joint_failure_reopens_selection():
    edition = term("edition")

    def with_edition(p: Port, value: str) -> Port:
        return p.model_copy(
            update={
                "meaning": Meaning(
                    terms=p.meaning.terms,
                    facets=(Facet(dimension=edition, allowed=(value,)),),
                )
            }
        )

    a, b, c = map(port, ("a", "b", "c"))
    final = tool("final", c, a, b).model_copy(
        update={"agreements": (Agreement(ports=("a", "b"), dimension=edition),)}
    )
    cat = catalog(
        final,
        tool("a0", with_edition(a, "old")),
        tool("a1", with_edition(a, "new")),
        tool("b0", with_edition(b, "new")),
        tool("b1", with_edition(b, "other")),
    )
    r = solve(draft(c), cat)
    assert r.state == "suggested" and r.changes and r.changes.definition
    assert {m.version.method for m in r.changes.definition.methods} == {
        "owner",
        "final",
        "a1",
        "b0",
    }
    assert any(t.event == "joint_conflict" for t in r.trace)
    assert solve(draft(c), cat, budget=Budget(choices=3)).state == "limited"


def test_conditions_not_derived_from_conflicting_candidates():
    mode = port("mode").model_copy(
        update={"scalar": Scalar(kind="text", choices=("photo", "pdf"))}
    )
    result = port("document")
    a, b = tool("a", result), tool("b", result)
    cat = catalog(a, b, extra=(mode,))
    policy = CaseRule(
        output=result.key,
        selector=mode.key,
        cases=(("photo", a.version), ("pdf", b.version)),
    )
    d = draft(result).model_copy(update={"inputs": (mode,), "cases": (policy,)})
    r = solve(d, cat)
    assert r.changes and r.changes.definition
    assert review(r.changes.definition).size.leaves == 1
    assert len(r.changes.procedure) == 2
    single = solve(draft(result), cat)
    assert single.changes and len(single.changes.procedure) == 1


def test_map_requires_bounded_source_and_review_independent_from_search():
    row, receipt = port("order"), port("receipt")
    batch = Batch(identity="order_id", minimum=1, maximum=8)
    many = row.model_copy(update={"batch": batch})
    target = receipt.model_copy(update={"batch": batch})
    d = draft(target).model_copy(update={"inputs": (many,)})
    cat = catalog(tool("accept", receipt, row))
    r = solve(d, cat)
    assert r.changes and r.changes.definition
    assert review(r.changes.definition).size.leaves == 8
    assert r.changes.procedure[0].each == "order"
    changed = d.model_copy(update={"outputs": (receipt,)})
    with pytest.raises(Rejected, match="changed_commitment"):
        check_draft(Index(changed, cat), r.changes.definition)


def test_cycles_search_boundary_and_no_fake_capability_gap():
    a, b = port("a"), port("b")
    d = draft(a)
    cat = catalog(tool("aa", a, b), tool("bb", b, a))
    assert solve(d, cat).state == "waiting"
    alt = tool("origin", b, fee=4)
    assert solve(d, catalog(*cat.methods, alt)).state == "suggested"
    snap = catalog(tool("only", a, b))
    no = snap.model_copy(
        update={
            "findings": (Boundary(requirement=b, reason="missing", evidence="probe"),)
        }
    )
    assert solve(d, no).state == "gap"
    assert (
        solve(d.model_copy(update={"checks": ()}), catalog(tool("basic", a))).state
        == "needs_checks"
    )


def test_local_creative_review_is_not_implicit_approval_or_hidden_computation():
    a, b = port("first"), port("second")
    package = Port(
        key="receipts",
        meaning=port("pair").meaning,
        pack_fields=True,
        columns=tuple(
            Column(key=p.key, meaning=p.meaning, scalar=Scalar(kind="text"))
            for p in (a, b)
        ),
    )
    d = draft(package)
    cat = catalog(tool("a", a), tool("b", b), extra=(package,))
    r = solve(d, cat)
    assert not r.changes and len(r.questions) == 1
    q = r.questions[0]
    idea = Proposal(
        explanation="两份回执分别交付",
        basis="manifest",
        risk="缺少其中一份",
        kind="collect",
        parts=(Part(key="first", use="第一份"), Part(key="second", use="第二份")),
    )
    req = propose(
        q, idea.model_dump_json().encode(), allowed_bases=frozenset({"manifest"})
    )
    accept = Decision(
        request=req, seen=req.fingerprint(), action="accept", receipt="local"
    )
    result = solve(d, cat, decisions=(accept,))
    assert result.state == "suggested"
    assert [t.wave for t in result.trace if t.event == "selected"] == [2, 2]
    assert (
        solve(d, cat, decisions=(accept.model_copy(update={"action": "stop"}),)).state
        == "stopped"
    )
    revise = solve(d, cat, decisions=(accept.model_copy(update={"action": "revise"}),))
    with pytest.raises(ValueError, match="repeated"):
        propose(
            revise.questions[0],
            idea.model_dump_json().encode(),
            allowed_bases=frozenset({"manifest"}),
        )
    with pytest.raises(ValueError, match="stale"):
        solve(d.model_copy(update={"goal": "变更"}), cat, decisions=(accept,))


def test_agent_proposal_bound_to_quote_template_and_base_revision():
    p = port("sample")
    vocab = vocabulary(extra=(p,))
    d = draft()
    req = FormRequest(
        operation="request",
        draft=d.fingerprint(),
        vocabulary=vocab.fingerprint(),
        slots=(SlotRequest(key="out", direction="output", templates=(p,)),),
    )
    item = Suggestion(
        key="out", direction="output", quote="签收明细", template=p.fingerprint()
    )
    raw = Suggestions(items=(item,)).model_dump_json().encode()
    view = preview(d, vocab, req, req.fingerprint(), raw)
    assert not d.outputs and view.proposed.outputs[0].key == "out" and not view.pending
    with pytest.raises(ValueError, match="stale"):
        preview(view.proposed, vocab, req, req.fingerprint(), raw)
    for invalid in (
        raw.replace(b'"out"', b'"private"'),
        raw.replace(b'"items"', b'"approved":true,"items"'),
        raw.replace("签收".encode(), b"fake"),
        raw + raw,
    ):
        with pytest.raises(ValueError):
            preview(d, vocab, req, req.fingerprint(), invalid)


def test_planning_uses_the_disclosure_rule_not_a_convenient_existing_edition():
    from app.domain.method_contract.model import ReadingPolicy

    p = port("finding")

    def channel(**options):
        rule = ReadingPolicy(kind="publication", formats=("table",), **options)
        return p.model_copy(
            update={
                "meaning": Meaning(
                    terms=p.meaning.terms, evidence=("publication",), reading=rule
                )
            }
        )

    goal = channel(modes=("as_of",), initial_only=True)
    a = tool(
        "latest", channel(modes=("latest",), initial_only=True, max_age_seconds=30)
    )
    b = tool("corrected", channel(modes=("as_of",)))
    c = tool("original", goal)
    d = draft(goal)
    cat = catalog(a, b, c)
    assert [o.method.version for o in Index(d, cat).candidates(goal)] == [c.version]
    assert solve(d, cat).state == "suggested"
    assert solve(d, catalog(a, b)).state != "suggested"
