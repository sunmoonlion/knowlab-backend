from itertools import product

import pytest
from expert_examples import expert, package, port, term, tool, version, vocabulary, wire

from app.domain.method_contract.capacity import Size
from app.domain.method_contract.model import (
    Batch,
    Binding,
    Call,
    Column,
    Definition,
    Facet,
    Guard,
    Meaning,
    Port,
    Relation,
    Route,
    Scalar,
    Source,
    Vocabulary,
)
from app.domain.method_contract.quality import Semantics, joint
from app.domain.method_contract.review import Rejected, review
from app.domain.method_contract.values import (
    Cell,
    Evidence,
    Row,
    Value,
    project,
    verify_value,
)
from app.domain.method_contract.wire import decode


def test_no_lexical_or_reverse_inference():
    src = port("output_01", "local")
    dst = port("input_02", "all")
    a, b = term("local"), term("all")
    relation = Relation(
        source=a, target=b, purpose="research", decision="specialization"
    )
    vocab = Vocabulary(revision="one", terms=(a, b), relations=(relation,))
    rules = Semantics(vocab, "research")
    assert rules.check(src, dst).decisions == ("specialization",)
    assert not rules.check(dst, src).direct
    assert not Semantics(vocab, "publication").check(src, dst).direct
    assert rules.check(src, src).direct
    changed = src.model_copy(update={"meaning": Meaning(terms=(term("local", "2"),))})
    assert rules.check(changed, src).status == "unknown"
    with pytest.raises(ValueError):
        Meaning(terms=())


def test_definition_guarantees_and_independent_joint_choices():
    dim = term("edition")

    def offered(*options: str) -> Port:
        return Port(
            key="amount",
            meaning=Meaning(
                terms=(term("net"),),
                facets=(Facet(dimension=dim, allowed=options),),
                unit="yuan",
            ),
            scalar=Scalar(kind="decimal", scale=2),
        )

    a, b, c = offered("v1", "v2"), offered("v2", "v3"), offered("v3", "v1")
    rules = Semantics(vocabulary(extra=(a,)), "research")
    assert rules.check(offered("v1"), a).direct
    assert not rules.check(a, offered("v1")).direct
    assert joint((a, b, c), dim).status == "incompatible"
    assert joint((a, b), dim).status == "unknown"
    assert joint((offered("v1"), offered("v1")), dim).direct
    for src, dst in product((a, b, c), repeat=2):
        assert rules.check(src, dst).direct == (src == dst)
    for delta in ({"unit": "wan"}, {"role": "peer"}, {"evidence": ("page",)}):
        need = a.model_copy(update={"meaning": a.meaning.model_copy(update=delta)})
        assert not rules.check(a, need).direct


def test_output_coverage_projection_and_exact_precision():
    field = Column(
        key="net",
        meaning=Meaning(terms=(term("net"),), unit="CNY"),
        scalar=Scalar(kind="decimal", scale=2),
    )
    p = Port(
        key="annual",
        meaning=port("annual").meaning,
        columns=(field,),
        batch=Batch(identity="period", minimum=1, maximum=5, required_ids=("2025",)),
    )
    strict = p.model_copy(
        update={"batch": Batch(identity="period", minimum=5, maximum=5)}
    )
    rules = Semantics(vocabulary(extra=(p,)), "research")
    assert rules.check(p, strict).reason == "coverage"
    row = Row(
        identity="2025", cells=(Cell(column="net", value="100000000000000001.01"),)
    )
    value = Value(
        key="annual",
        rows=(row,),
        coverage=Evidence(kind="coverage", source=version("audit"), location="periods"),
    )
    verify_value(p, value)
    verify_value(p.field("net"), project(value, "net", "net"))
    for invalid in ((row, row), (), (row.model_copy(update={"identity": "2024"}),)):
        with pytest.raises(ValueError):
            verify_value(p, value.model_copy(update={"rows": invalid}))
    for raw in (True, 0, "0.0", "0.001", "1e2", "NaN", "-0.01 "):
        with pytest.raises(ValueError):
            verify_value(
                p,
                Value(
                    key="annual",
                    coverage=value.coverage,
                    rows=(
                        Row(identity="2025", cells=(Cell(column="net", value=raw),)),
                    ),
                ),
            )


@pytest.mark.parametrize(
    "raw",
    [
        b'{"x":0,"x":1}',
        b'{"x":0,"\\u0078":1}',
        b'{"x":NaN}',
        b"{}",
        b"{}{}",
        b"pre {}",
        b"[]",
        b"{",
    ],
)
def test_no_partial_or_duplicate_json(raw):
    with pytest.raises(ValueError):
        decode(Definition, raw)


def test_exhaustive_cases_and_authority_without_splicing():
    out = port("report")
    mode = port("mode").model_copy(
        update={"scalar": Scalar(kind="text", choices=("a", "b"))}
    )
    leaf = tool("read", out)
    ga, gb = (Guard(fact=Source(port="mode"), equals=x) for x in ("a", "b"))
    ca, cb = (Call(key=x.equals, method=leaf.version, when=x) for x in (ga, gb))
    routes = tuple(
        Route(source=Source(step=g.equals, port="report"), when=g) for g in (ga, gb)
    )
    exp = Binding(target="report", routes=routes)
    m = expert("summary", (mode,), (out,), (ca, cb), (exp,), (leaf,))
    d = package(m, leaf)
    assert review(decode(Definition, d.model_dump_json().encode())).size == Size(
        2, 2, 1, 1
    )
    assert review(d).attempts == 1 and review(d).local_steps == 1
    assert review(d).loads[0].attempts == 1
    split = tuple(
        leaf.rights[0].model_copy(update={"fields": (f,)}) for f in ("id", "data")
    )
    for delta, why in [
        ({"rights": split}, "parent_right"),
        ({"exports": (Binding(target="report", routes=routes[:1]),)}, "incomplete"),
        ({"exports": (wire("report", "report", "a"),)}, "export_requires"),
        ({"calls": (ca.model_copy(update={"after": ("a",)}), cb)}, "cycle"),
    ]:
        with pytest.raises(Rejected, match=why):
            review(package(m.model_copy(update=delta), leaf))


def test_per_object_limits_and_orphans():
    batch = Batch(identity="subject", minimum=1, maximum=3)
    a, b, c, d = map(port, ("a", "b", "c", "d"))
    a_rows = a.model_copy(update={"batch": batch})
    c_rows = c.model_copy(update={"batch": batch})
    f, g, h = tool("f", b, a), tool("g", c, b), tool("h", d, c_rows)
    child = expert(
        "child",
        (a,),
        (c,),
        (
            Call(key="i", method=f.version, inputs=(wire("a", "a"),)),
            Call(key="j", method=g.version, inputs=(wire("b", "b", "i"),)),
        ),
        (wire("c", "c", "j"),),
        (f, g),
    )
    root = expert(
        "root",
        (a_rows,),
        (d,),
        (
            Call(key="map", method=child.version, each="a", inputs=(wire("a", "a"),)),
            Call(key="join", method=h.version, inputs=(wire("c", "c", "map"),)),
        ),
        (wire("d", "d", "join"),),
        (child, h),
    )
    demand = review(package(root, child, f, g, h))
    assert demand.size == Size(3, 11, 7, 7)
    assert (demand.local_steps, demand.largest_batch, demand.attempts) == (4, 3, 7)
    assert sorted(q.attempts for q in demand.loads) == [1, 3, 3]
    with pytest.raises(Rejected, match="size"):
        review(
            package(
                root.model_copy(
                    update={"limits": root.limits.model_copy(update={"nodes": 10})}
                ),
                child,
                f,
                g,
                h,
            )
        )
    with pytest.raises(Rejected, match="unused_version"):
        review(package(root, child, f, g, h, tool("ignored", a)))


def test_member_and_joint_acceptance_are_properties_of_the_declared_output():
    from app.domain.method_contract.model import MemberRule, Method

    p = port("numbers", "count")
    m = tool("counter", p)
    criterion = m.checks[0]
    rule = MemberRule(rule=version("object"), early=True, minimum_accepted=1)
    each = criterion.model_copy(update={"members": rule})
    with pytest.raises(ValueError, match="requires a collection"):
        Method.model_validate({**m.model_dump(), "checks": (each,)})
    batch = Batch(identity="line", minimum=2, maximum=3)
    with pytest.raises(ValueError, match="cannot weaken"):
        Method.model_validate(
            {
                **m.model_dump(),
                "checks": (each,),
                "outputs": (p.model_copy(update={"batch": batch}),),
            }
        )
    for dep, msg in (("numbers", "circular"), ("missing", "unknown joint")):
        check = criterion.model_copy(update={"requires": (dep,)})
        with pytest.raises(ValueError, match=msg):
            Method.model_validate({**m.model_dump(), "checks": (check,)})


def test_requested_edition_read_format_and_coverage_cannot_be_guessed():
    from app.domain.method_contract.model import ReadingPolicy

    p = port("report")
    need = ReadingPolicy(
        kind="annual",
        modes=("latest",),
        formats=("original", "rows"),
        source="issuer",
        max_age_seconds=60,
        initial_only=True,
    )

    def item(policy):
        return p.model_copy(
            update={
                "meaning": Meaning(
                    terms=p.meaning.terms, evidence=("annual",), reading=policy
                )
            }
        )

    rules = Semantics(Vocabulary(revision="demo", terms=p.meaning.terms), "research")
    for update in (
        {"formats": ("original",)},
        {"max_age_seconds": 61},
        {"source": "other"},
        {"initial_only": False},
        {"modes": ("as_of",), "max_age_seconds": None},
    ):
        changed = ReadingPolicy.model_validate({**need.model_dump(), **update})
        assert rules.check(item(changed), item(need)).reason == "knowledge_use"
    assert rules.check(
        item(need.model_copy(update={"max_age_seconds": 45})), item(need)
    ).direct
    assert rules.check(item(None), item(need)).reason == "knowledge_use"
    with pytest.raises(ValueError, match="freshness"):
        ReadingPolicy(kind="annual", modes=("latest",), formats=("original",))
    with pytest.raises(ValueError, match="citation"):
        Meaning(terms=p.meaning.terms, reading=need)
    with pytest.raises(ValueError, match="together"):
        ReadingPolicy(
            kind="annual", modes=("fixed",), formats=("original",), fixed_revision="v2"
        )
