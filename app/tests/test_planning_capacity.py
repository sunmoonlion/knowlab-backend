"""A host limit and an author limit can independently rule out a correct graph."""

import pytest
from expert_examples import port, tool
from test_expert_planning import catalog, draft

from app.domain.method_contract.model import Batch, Limits
from app.domain.method_contract.review import Rejected
from app.domain.planning.catalog import Index
from app.domain.planning.graph import check_draft
from app.domain.planning.search import solve


def test_attempts_charge_and_environment_are_checked_without_any_actual_values():
    device, reading = port("instrument"), port("observation")
    batch = Batch(identity="sample", minimum=1, maximum=4)
    need = reading.model_copy(update={"batch": batch})
    instruments = device.model_copy(update={"batch": batch})
    application = tool("observe", reading, device, fee=6).model_copy(
        update={"max_attempts": 2, "attempt_cost": 3}
    )
    catalogued = catalog(application)
    d = draft(need).model_copy(update={"inputs": (instruments,)})
    plan = solve(d, catalogued)
    assert plan.state == "suggested" and plan.changes and plan.changes.definition
    assert plan.demand and plan.demand.size.cost == 24
    assert plan.demand.attempts == 8 and plan.demand.size.leaves == 4
    assert plan.capacity_revision == catalogued.capacity.revision
    agreement = plan.changes.definition
    resource = plan.demand.loads[0]
    for delta, reason in [
        ({"max_batch": 3}, "batch_capacity"),
        ({"currency": "USD"}, "currency"),
        ({"cost": 23}, "budget_capacity"),
        ({"attempts": 7}, "attempts_capacity"),
        (
            {"quotas": (resource.model_copy(update={"attempts": 7}),)},
            "resource_capacity",
        ),
        ({"quotas": ()}, "resource_capacity"),
    ]:
        changed = catalogued.model_copy(
            update={
                "capacity": catalogued.capacity.model_copy(
                    update={"revision": "smaller", **delta}
                )
            }
        )
        answer = solve(d, changed)
        assert answer.state == "conflict" and answer.gaps[0].reason == reason
        assert answer.changes is None and answer.capacity_revision == "smaller"
        with pytest.raises(Rejected, match=reason):
            check_draft(Index(d, changed), agreement)
    cheaper = d.model_copy(update={"limits": Limits(currency="CNY", cost=23)})
    assert solve(cheaper, catalogued).gaps[0].reason == "cost"
    child = application.model_copy(update={"attempt_cost": 4})
    assert solve(d, catalog(child)).gaps[0].reason == "cost"


def test_two_paths_using_the_same_resource_count_actions_not_field_grants():
    x, y = port("turbidity"), port("acidity")
    left = tool("sample", x)
    right = tool("ph", y).model_copy(update={"rights": left.rights})
    permissions = left.rights[0]
    left = left.model_copy(
        update={
            "rights": tuple(
                permissions.model_copy(update={"fields": (f,)})
                for f in permissions.fields
            )
        }
    )
    context = catalog(left, right)
    outcome = solve(draft(x, y), context)
    assert outcome.demand and len(outcome.demand.loads) == 1
    assert outcome.demand.loads[0].attempts == 2
