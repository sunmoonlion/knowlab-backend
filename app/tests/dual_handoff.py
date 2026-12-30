"""Offline producer and recipient. The catalog and brief below are test fixtures."""

import sys

from test_planning_approach import adopt, example

from app.domain.method_contract.wire import decode
from app.domain.planning.catalog import Catalog
from app.domain.planning.search import solve
from app.domain.planning.seed import receive


def emit() -> None:
    d, cat, brief, idea = example()
    selected = solve(d, cat, reviewed=adopt(d, cat, brief, idea))
    assert selected.changes and selected.changes.definition
    definition = selected.changes.definition
    assert [c.method.method for c in selected.changes.procedure] == [
        "evaluate",
        "independent",
        "fetch",
    ]
    # Line one models normal registered consumption. All other lines merely
    # supply identical synthetic setup to the other isolated Python process.
    print(definition.fingerprint(), definition.model_dump_json())
    for model in (d, cat, brief, idea):
        print(model.model_dump_json())


def check() -> None:
    _, cat, _, _ = example()
    raw = sys.stdin.buffer.read()
    terms = frozenset(decode(Catalog, cat.model_dump_json().encode()).vocabulary.terms)
    seed = receive(raw, terms)
    assert seed.basis == "delivered"
    assert seed.outputs[0][0].term_id == "assessment"
    assert len(seed.hints) == 3
    try:
        receive(raw, frozenset())
    except ValueError:
        print("PASS accepted only as vocabulary-checked hints, no grants")
    else:
        raise AssertionError("receiver failed to recheck terms")
