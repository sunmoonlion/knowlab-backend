"""Synthetic catalog builder shared by independent review and planning tests."""

from app.domain.method_contract.capacity import Capacity, Quota
from app.domain.method_contract.model import (
    Binding,
    Call,
    Check,
    Definition,
    Limits,
    Meaning,
    Method,
    Port,
    Right,
    Route,
    Scalar,
    Source,
    Term,
    Version,
    Vocabulary,
)


def version(name: str, rev: str = "1") -> Version:
    return Version(method=name, revision=rev)


def term(name: str, rev: str = "1") -> Term:
    return Term(scope="demo", term_id=name, revision=rev)


def port(name: str, concept: str | None = None) -> Port:
    return Port(
        key=name,
        meaning=Meaning(terms=(term(concept or name),)),
        scalar=Scalar(kind="text"),
    )


def checks(*outputs: Port) -> tuple[Check, ...]:
    return tuple(Check(output=p.key, rule=version(f"check.{p.key}")) for p in outputs)


def right(name: str) -> Right:
    return Right(
        resource=version(name),
        account="demo",
        operation="read",
        scope="demo",
        purpose="research",
        destination="project",
        fields=("id", "data"),
    )


def tool(
    name: str, out: Port, *args: Port, fee: int = 1, reuse: bool = False
) -> Method:
    return Method(
        version=version(name),
        tool=version(f"impl.{name}"),
        purpose="research",
        inputs=args,
        outputs=(out,),
        checks=checks(out),
        rights=(right(name),),
        limits=Limits(currency="CNY", cost=fee),
        reusable=reuse,
    )


def wire(to: str, key: str, step: str | None = None) -> Binding:
    return Binding(target=to, routes=(Route(source=Source(step=step, port=key)),))


def expert(
    name: str,
    inputs: tuple[Port, ...],
    outputs: tuple[Port, ...],
    calls: tuple[Call, ...],
    exports: tuple[Binding, ...],
    children: tuple[Method, ...],
) -> Method:
    return Method(
        version=version(name),
        purpose="research",
        inputs=inputs,
        outputs=outputs,
        calls=calls,
        exports=exports,
        checks=checks(*outputs),
        rights=tuple(dict.fromkeys(r for m in children for r in m.rights)),
        limits=Limits(currency="CNY", cost=100),
    )


def vocabulary(*methods: Method, extra: tuple[Port, ...] = ()) -> Vocabulary:
    ports = (*extra, *(p for m in methods for p in (*m.inputs, *m.outputs)))
    meanings = [x for p in ports for x in (p.meaning, *(c.meaning for c in p.columns))]
    terms = tuple(
        dict.fromkeys(
            t for m in meanings for t in (*m.terms, *(f.dimension for f in m.facets))
        )
    )
    return Vocabulary(revision="catalog1", terms=terms)


def package(main: Method, *methods: Method) -> Definition:
    return Definition(
        schema_version="sunmoon.expert.2",
        root=main.version,
        methods=(main, *methods),
        vocabulary=vocabulary(main, *methods),
    )


def capacity(*methods: Method) -> Capacity:
    resources = dict.fromkeys(r.resource for m in methods for r in m.rights)
    return Capacity(
        revision="lab-v1",
        currency="CNY",
        cost=10000,
        max_batch=100,
        attempts=300,
        quotas=tuple(Quota(resource=r, attempts=300) for r in resources),
    )
