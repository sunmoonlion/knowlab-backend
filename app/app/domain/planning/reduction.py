"""Return established facts to their exact consumers without advancing the wave."""

from collections import defaultdict
from collections.abc import Iterable

from app.domain.method_contract.model import Port

from .catalog import Index, Option
from .graph import Need, Pick


def grounded(picks: dict[str, Pick]) -> set[str]:
    """A parent waits for ALL arguments, including every approved pack field."""
    waiting: dict[str, dict[str, set[str | None]]] = defaultdict(
        lambda: defaultdict(set)
    )
    ready: set[str] = set()
    for key in sorted(picks, key=lambda k: len(picks[k].need.ancestry), reverse=True):
        p = picks[key]
        resolved = {arg.key for arg, _ in p.arguments}
        returned = waiting[key]
        for arg in p.option.method.inputs:
            got = returned.get(arg.key)
            if got == {None} or (
                arg.pack_fields and got == {c.key for c in arg.columns}
            ):
                resolved.add(arg.key)
        if resolved == {arg.key for arg in p.option.method.inputs}:
            ready.add(key)
            if p.need.parent:
                waiting[p.need.parent][p.need.goal.key].add(p.need.column)
    return ready


def reusable(
    index: Index, picks: dict[str, Pick], waiting: Iterable[Need]
) -> dict[str, Pick]:
    """Reuse already grounded calls with stable caller inputs only.

    Retain the independent choice at each use. If the initial use is dropped,
    the remaining consumer can still derive the standalone call. Nested results
    are shared at materialization only when all dependencies prove identical.
    """
    out: dict[str, Pick] = {}
    eligible = [
        p
        for p in picks.values()
        if p.option.method.reusable
        and not p.option.each
        and len(p.arguments) == len(p.option.method.inputs)
    ]
    if not eligible:
        return out
    for n in waiting:
        if not n.parent or n.column:
            continue
        sources: list[tuple[Pick, Port]] = []
        for p in eligible:
            if p.need.guard != n.guard or p.option.method.version in n.ancestry:
                continue
            for provided in p.option.method.outputs:
                if index.rules.check(provided, n.goal).direct:
                    sources.append((p, provided))
        if len(sources) == 1:
            selected, port = sources[0]
            candidate = Option(selected.option.method, port, None)
            alternatives = tuple(
                other for other in index.candidates(n.goal) if other != candidate
            )
            out[n.position] = Pick(n, candidate, alternatives, selected.arguments)
    return out
