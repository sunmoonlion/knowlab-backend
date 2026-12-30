"""Compare solver decisions with finite independent oracles, without a model."""

from itertools import product

from expert_examples import capacity, checks, port, term, tool, version, vocabulary
from planning_permits import grants

from app.domain.method_contract.model import Agreement, Facet, Limits, Meaning
from app.domain.planning.catalog import Catalog
from app.domain.planning.draft import Draft
from app.domain.planning.search import solve


def test_four_independent_inputs_must_have_one_common_edition():
    edition = term("edition")
    slots = tuple(port(f"slot_{i}") for i in range(4))
    out = port("report")
    ag = Agreement(ports=tuple(p.key for p in slots), dimension=edition)
    root = tool("report", out, *slots).model_copy(update={"agreements": (ag,)})
    d = Draft(
        author="writer",
        composition="personal",
        version=version("review"),
        goal="交齐四份同版凭据",
        purpose="research",
        outputs=(out,),
        checks=checks(out),
        limits=Limits(currency="CNY", cost=8),
    )
    variants = {}
    for i in range(8):
        slot = slots[i // 2]
        for v in ("old", "new"):
            m = Meaning(
                terms=slot.meaning.terms,
                facets=(Facet(dimension=edition, allowed=(v,)),),
            )
            variants[i, v] = tool(f"choice{i}", slot.model_copy(update={"meaning": m}))
    vocab = vocabulary(root, *variants.values())
    passed = 0
    for row in product(("", "old", "new"), repeat=8):
        # Independent truth table: enumerate all 16 pairs of choices.
        possible = any(
            chosen[0] and len(set(chosen)) == 1
            for bits in product((0, 1), repeat=4)
            for chosen in [tuple(row[2 * i + b] for i, b in enumerate(bits))]
        )
        methods = (root, *(variants[i, v] for i, v in enumerate(row) if v))
        catalog = Catalog(
            checked_at=10,
            vocabulary=vocab,
            revision="oracle",
            complete=True,
            methods=methods,
            capacity=capacity(*methods),
            grants=grants(*methods),
        )
        r = solve(d, catalog)
        assert (r.state == "suggested") == possible, (row, r)
        if possible:
            assert r.changes and r.changes.definition
            selected = [
                m.version.method
                for m in r.changes.definition.methods
                if m.tool and m != root
            ]
            assert len(selected) == 4 and len({row[int(s[-1])] for s in selected}) == 1
            passed += 1
    assert passed == 1234


def test_reachable_by_independent_forward_closure_with_cycles_and_choices():
    # The oracle starts at ground facts and only adds facts. It never visits an
    # ancestor, prunes siblings, compares costs, or asks for a creative proposal.
    a, b, c, d = (port(k) for k in "abcd")
    rules = (
        (a, (b, c)),
        (a, (d,)),
        (b, (a,)),
        (b, (d,)),
        (c, (b,)),
        (d, (c,)),
        (b, ()),
        (c, ()),
        (d, ()),
    )
    catalog = tuple(tool(f"op{i}", head, *body) for i, (head, body) in enumerate(rules))
    vocab = vocabulary(*catalog)
    goal = Draft(
        author="writer",
        composition="personal",
        version=version("full"),
        goal="取得 a 和 b",
        purpose="research",
        outputs=(a, b),
        checks=checks(a, b),
        limits=Limits(currency="CNY", cost=60),
    )
    solutions = 0
    for enabled in product((False, True), repeat=len(rules)):
        chosen = tuple(i for i, include in enumerate(enabled) if include)
        known = set()
        while True:
            new = {rules[i][0] for i in chosen if set(rules[i][1]) <= known}
            if new <= known:
                break
            known.update(new)
        possible = {a, b} <= known
        scope = Catalog(
            checked_at=10,
            revision="finite",
            complete=True,
            vocabulary=vocab,
            methods=catalog,
            capacity=capacity(*catalog),
            grants=grants(*(catalog[i] for i in chosen)),
        )
        r = solve(goal, scope)
        assert (r.state == "suggested") == possible, (chosen, r)
        solutions += possible
    assert solutions == 224
