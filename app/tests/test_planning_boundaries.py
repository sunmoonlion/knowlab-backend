"""Counterexamples to publication by name, access inheritance and false closure."""

import pytest
from expert_examples import checks, expert, port, tool, wire
from planning_permits import grants
from test_expert_planning import catalog, draft

from app.domain.method_contract.model import Call, Meaning, Term
from app.domain.method_contract.review import Rejected
from app.domain.planning.catalog import Index
from app.domain.planning.graph import check_draft
from app.domain.planning.search import Budget, solve


def test_embedded_grant_is_not_a_direct_call_grant():
    x, y = port("x"), port("y")
    inner = tool("internal", y, x)
    wrapper = expert(
        "visible",
        (x,),
        (y,),
        (Call(key="inside", method=inner.version, inputs=(wire("x", "x"),)),),
        (wire("y", "y", "inside"),),
        (inner,),
    )
    d = draft(y).model_copy(update={"inputs": (x,)})
    scope = catalog(wrapper, inner).model_copy(update={"grants": grants(wrapper)})
    assert not solve(d, scope).changes
    grant = (wrapper.version, "inside", inner.version)
    cat = scope.model_copy(update={"grants": grants(wrapper, embedded=(grant,))})
    outcome = solve(d, cat)
    assert outcome.changes and outcome.changes.definition
    assert [p.method for p in outcome.changes.procedure] == [wrapper.version]
    assert all(t.method != inner.version for t in outcome.trace)
    source = outcome.changes.definition
    root = source.methods[0]
    attack = root.model_copy(
        update={"calls": (root.calls[0].model_copy(update={"method": inner.version}),)}
    )
    with pytest.raises(Rejected, match="dependency_not_granted"):
        check_draft(
            Index(d, cat), source.model_copy(update={"methods": (attack, inner)})
        )


def test_reuse_already_selected_source_without_starting_another_wave():
    report, x = port("report"), port("table")
    provider = tool("read", x, reuse=True)
    consumer = tool("analytics", report, x)
    result = solve(
        draft(x, report), catalog(provider, consumer), budget=Budget(waves=1)
    )
    assert result.state == "suggested" and result.changes
    assert len(result.changes.procedure) == 2
    assert any(t.event == "shared_source" for t in result.trace)
    assert [t.target for t in result.trace if t.event == "inputs_returned"][
        -1
    ] == "report"
    private = provider.model_copy(update={"reusable": False})
    assert (
        solve(
            draft(x, report), catalog(private, consumer), budget=Budget(waves=1)
        ).state
        == "limited"
    )


def test_definition_unknown_revision_does_not_trigger_creative_request():
    x = port("count")
    unknown = Term(scope="demo", term_id="count", revision="2")
    wanted = x.model_copy(update={"meaning": Meaning(terms=(unknown,))})
    outcome = solve(draft(wanted), catalog(tool("read", x)))
    assert outcome.state == "waiting" and not outcome.questions
    assert outcome.gaps[0].reason == "unknown_term"


def test_two_equal_roles_require_a_choice_and_cannot_be_merged_by_name():
    x, other = port("company"), port("peer", "company")
    y = port("annual")
    d = draft(y).model_copy(update={"inputs": (x, other)})
    c = catalog(tool("finance", y, x))
    r = solve(d, c)
    assert r.state == "waiting" and r.gaps[0].reason == "ambiguous_input"


def test_no_promotion_of_a_candidate_or_extra_grant_at_review():
    x, y = port("statement"), port("ratio")
    d = draft(y).model_copy(update={"inputs": (x,)})
    source = tool("ratio", y, x)
    cat = catalog(source)
    r = solve(d, cat)
    assert r.changes and r.changes.definition
    package = r.changes.definition
    root = package.methods[0]
    wider = root.model_copy(
        update={"rights": (*root.rights, *tool("upload", x).rights)}
    )
    with pytest.raises(Rejected, match="excess_right"):
        check_draft(
            Index(d, cat), package.model_copy(update={"methods": (wider, source)})
        )
    with pytest.raises(Rejected, match="changed_commitment"):
        check_draft(Index(d.model_copy(update={"checks": checks(x)}), cat), package)


def test_many_unusable_options_are_not_reported_as_a_capability_gap():
    x = port("x")
    y = port("y")
    d = draft(x)
    same = [tool("read" + str(i), x, y) for i in range(8)]
    r = solve(d, catalog(*same), budget=Budget(choices=2))
    assert r.state == "limited"
    assert r.examined == 2 and not r.changes


def test_known_revisions_without_an_approved_relation_wait_for_clarification():
    original = port("margin")
    current = original.model_copy(
        update={
            "meaning": Meaning(
                terms=(Term(scope="demo", term_id="margin", revision="2"),)
            )
        }
    )
    outcome = solve(draft(current), catalog(tool("margin", original), extra=(current,)))
    assert outcome.state == "waiting" and not outcome.questions
    assert outcome.gaps[0].reason == "unresolved_semantics"


def test_requirement_preview_retains_nested_approval_and_input_location():
    x, y = port("id"), port("records")
    lower = tool("database", y, x).model_copy(update={"approvals": ("consent",)})
    top = expert(
        "records",
        (x,),
        (y,),
        (Call(key="query", method=lower.version, inputs=(wire("id", "id"),)),),
        (wire("records", "records", "query"),),
        (lower,),
    )
    d = draft(y).model_copy(update={"inputs": (x,)})
    scope = catalog(top, lower).model_copy(
        update={
            "grants": grants(top, embedded=((top.version, "query", lower.version),)),
        }
    )
    change = solve(d, scope).changes
    assert change and len(change.inherited) == 2
    nested = change.inherited[1]
    assert tuple(c.key for c in nested.path) == ("s0", "query")
    assert nested.approvals == ("consent",) and nested.rights == lower.rights
    assert nested.path[-1].inputs == (wire("id", "id"),)


def test_direct_equally_priced_solution_beats_another_wave():
    x, y = port("x"), port("y")
    cat = catalog(tool("a", y, x), tool("b", y))
    r = solve(draft(y), cat, budget=Budget(waves=1))
    assert r.state == "suggested" and r.changes
    assert r.changes.procedure[0].method.method == "b"


def test_incomplete_candidate_window_must_not_create_a_gap_or_prompt():
    x, y = port("x"), port("y")
    cat = catalog(tool("a", x, y), tool("b", x))
    d = draft(x).model_copy(update={"ceiling": cat.methods[1].rights})
    result = solve(d, cat, budget=Budget(window=1))
    assert result.state == "limited" and not result.questions
    assert result.gaps[0].reason == "catalog_window"
    assert solve(d, cat).state == "suggested"


def test_unavailable_alternative_does_not_become_a_confirmed_gap():
    from app.domain.planning.catalog import Boundary

    x, y, z = port("x"), port("y"), port("z")
    cat = catalog(tool("a", z, x), tool("b", z, y))
    scope = cat.model_copy(
        update={
            "findings": (
                Boundary(requirement=x, reason="unavailable", evidence="timeout"),
                Boundary(requirement=y, reason="missing", evidence="search"),
            )
        }
    )
    r = solve(draft(z), scope)
    assert r.state == "waiting" and not r.questions
    assert {gap.evidence for gap in r.gaps} == {"timeout", "search"}


def test_incomplete_search_takes_priority_over_a_missing_finding():
    from app.domain.planning.catalog import Boundary

    x = port("x")
    scope = catalog(extra=(x,)).model_copy(
        update={
            "complete": False,
            "findings": (
                Boundary(requirement=x, reason="missing", evidence="partial"),
            ),
        }
    )
    result = solve(draft(x), scope)
    assert result.state == "waiting" and result.gaps[0].reason == "incomplete"


def test_direct_use_comparison_and_personal_use_do_not_allow_publication():
    y = port("out")
    method = tool("listed", y)
    d = draft(y)
    scope = catalog(method)
    grant = scope.grants[0]
    own = solve(d, scope)
    assert own.changes and own.changes.definition
    for change in (
        {"use": "direct"},
        {"use": "comparison"},
        {"beneficiary": "someone"},
        {"registration": None},
        {"purpose": "another"},
        {"expires": 10},
    ):
        other = scope.model_copy(update={"grants": (grant.model_copy(update=change),)})
        assert not Index(d, other).candidates(y)
        with pytest.raises(Rejected, match="dependency_not_granted"):
            check_draft(Index(d, other), own.changes.definition)
    public = d.model_copy(update={"composition": "public"})
    assert not Index(public, scope).candidates(y)
    with pytest.raises(Rejected, match="dependency_not_granted"):
        check_draft(Index(public, scope), own.changes.definition)
    allowed = scope.model_copy(
        update={"grants": (grant.model_copy(update={"use": "public"}),)}
    )
    result = solve(public, allowed)
    assert result.changes and result.changes.definition
    assert result.draft != own.draft and result.catalog != own.catalog
    assert b"writer" not in result.changes.definition.model_dump_json().encode()
