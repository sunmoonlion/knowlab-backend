"""Emit only reviewed contract bytes, never the catalog or planning history."""

from expert_examples import capacity, checks, port, tool, version, vocabulary
from planning_permits import grants

from app.domain.method_contract.model import (
    Batch,
    Column,
    Definition,
    Limits,
    Meaning,
    Method,
    Port,
    Scalar,
)
from app.domain.method_contract.review import review
from app.domain.planning.catalog import Catalog, Index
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
from app.domain.planning.search import solve


def build(
    name: str,
    inputs: tuple[Port, ...],
    out: Port,
    methods: tuple[Method, ...],
    cases: tuple[CaseRule, ...] = (),
    nested: tuple[Method, ...] = (),
) -> Definition:
    d = Draft(
        author="writer",
        composition="personal",
        version=version(name),
        goal=name,
        purpose="research",
        inputs=inputs,
        outputs=(out,),
        checks=checks(out),
        limits=Limits(currency="CNY", cost=100),
        cases=cases,
    )
    catalog = Catalog(
        checked_at=10,
        revision="pinned",
        methods=methods + nested,
        capacity=capacity(*methods, *nested),
        grants=grants(
            *methods,
            embedded=tuple(
                (m.version, c.key, c.method)
                for m in (*methods, *nested)
                for c in m.calls
            ),
        ),
        complete=True,
        vocabulary=vocabulary(*methods, *nested, extra=(*inputs, out)),
    )
    if name == "orders":
        original = d.model_copy(
            update={
                "goal": "逐个核算各仓订单，汇总净签收件数",
                "outputs": (),
                "checks": (),
            }
        )
        templates = (quantity("gross"), out)
        request = FormRequest(
            operation="draft_output",
            draft=original.fingerprint(),
            vocabulary=catalog.vocabulary.fingerprint(),
            slots=(SlotRequest(direction="output", key=out.key, templates=templates),),
        )
        reply = Suggestions(
            items=(
                Suggestion(
                    direction="output",
                    key=out.key,
                    quote="净签收件数",
                    template=out.fingerprint(),
                ),
            )
        )
        view = preview(
            original,
            catalog.vocabulary,
            request,
            request.fingerprint(),
            reply.model_dump_json().encode(),
        )
        assert not view.pending and view.suggestions == reply and not original.outputs
        # The author adopts the preview and the independent criterion.
        d = Draft.model_validate({**view.proposed.model_dump(), "checks": checks(out)})
    result = solve(d, catalog)
    if name == "observatory":
        assert len(result.questions) == 1 and not result.changes
        idea = Proposal(
            kind="collect",
            explanation="逐项交回两份观测记录",
            risk="原始记录缺测",
            basis="schedule",
            parts=tuple(Part(key=c.key, use=c.key) for c in out.columns),
        )
        request = propose(
            result.questions[0],
            idea.model_dump_json().encode(),
            allowed_bases=frozenset({"schedule"}),
        )
        result = solve(
            d,
            catalog,
            decisions=(
                Decision(
                    request=request,
                    seen=request.fingerprint(),
                    action="accept",
                    receipt="review1",
                ),
            ),
        )
    assert result.changes and result.changes.definition, result
    answer = result.changes.definition
    check_draft(Index(d, catalog), answer)
    return answer


def quantity(name: str) -> Port:
    return Port(
        key=name,
        meaning=Meaning(terms=port(name).meaning.terms, unit="piece"),
        scalar=Scalar(kind="integer", floor=0),
    )


def warehouse() -> Definition:
    order = port("order")
    signed, returned, net, total = map(quantity, ("signed", "returned", "net", "total"))
    courier = tool("delivery", signed, order)
    refund = tool("returns", returned, order).model_copy(
        update={"approvals": ("owner",)}
    )
    subtract = tool("subtract", net, signed, returned)
    parcel = build("parcel", (order,), net, (subtract, courier, refund))
    batch = Batch(identity="order", minimum=1, maximum=4)
    many = order.model_copy(update={"batch": batch})
    rows = net.model_copy(update={"batch": batch})
    mode = port("mode").model_copy(
        update={"scalar": Scalar(kind="text", choices=("audit", "posted"))}
    )
    posted = tool("posted", rows, many)
    policy = CaseRule(
        output="net",
        selector="mode",
        cases=(("audit", parcel.root), ("posted", posted.version)),
    )
    shipment = build(
        "shipment",
        (mode, many),
        rows,
        (parcel.methods[0], posted),
        (policy,),
        parcel.methods[1:],
    )
    # The child is an admitted expert with private internal methods. Pin the
    # root output to the verified path rather than repeating the child's work.
    answer = build(
        "orders",
        (mode, many),
        total,
        (
            tool("sum", total, rows),
            shipment.methods[0],
            tool("unused", port("weather")),
        ),
        nested=shipment.methods[1:],
    )
    return answer


def observatory() -> Definition:
    site = port("site")
    temp, wind = map(port, ("temperature", "wind"))
    out = Port(
        key="observations",
        meaning=port("observations").meaning,
        pack_fields=True,
        columns=tuple(
            Column(key=p.key, scalar=Scalar(kind="text"), meaning=p.meaning)
            for p in (temp, wind)
        ),
    )
    return build(
        "observatory",
        (site,),
        out,
        (tool("thermometer", temp, site), tool("anemometer", wind, site)),
    )


def annual() -> Definition:
    company, end = port("issuer"), port("closing_year")
    from app.domain.method_contract.model import ReadingPolicy

    policy = ReadingPolicy(
        kind="line", modes=("as_of",), formats=("table", "pages"), initial_only=True
    )
    ledger = Port(
        key="years",
        meaning=port("annual_statement").meaning,
        batch=Batch(identity="fiscal_year", minimum=3, maximum=3),
        columns=tuple(
            Column(
                key=k,
                meaning=Meaning(
                    terms=port(k).meaning.terms,
                    unit="CNY",
                    evidence=("line",),
                    reading=policy,
                ),
                scalar=Scalar(kind="decimal", scale=2),
            )
            for k in ("revenue", "cost")
        ),
    )
    total = Port(
        key="margin",
        meaning=Meaning(terms=port("gross_profit").meaning.terms, unit="CNY"),
        scalar=Scalar(kind="decimal", scale=2),
    )
    insufficient = ledger.model_copy(
        update={"batch": Batch(identity="fiscal_year", minimum=1, maximum=3)}
    )
    report = build(
        "three_year_profit",
        (company, end),
        total,
        (
            tool("a_partial", insufficient, company, end),
            tool("annual_reports", ledger, company, end),
            tool("calculate", total, ledger),
        ),
    )
    assert all(m.version.method != "a_partial" for m in report.methods)
    return report


def emit() -> None:
    for definition in (warehouse(), observatory(), annual()):
        review(definition)
        print(definition.fingerprint(), definition.model_dump_json())
