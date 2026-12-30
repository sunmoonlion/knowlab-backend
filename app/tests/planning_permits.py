"""Synthetic, application-issued planning evidence. No execution rights."""

from app.domain.method_contract.model import Method, Version
from app.domain.planning.catalog import PlanningGrant


def grants(
    *methods: Method, embedded: tuple[tuple[Version, str, Version], ...] = ()
) -> tuple[PlanningGrant, ...]:
    uses = [(m.version, None) for m in methods]
    uses.extend((child, (parent, step)) for parent, step, child in embedded)
    return tuple(
        PlanningGrant(
            receipt=f"right.{i}",
            beneficiary="writer",
            purpose="research",
            method=version,
            use="personal",
            registration=f"record.{i}",
            via=via,
        )
        for i, (version, via) in enumerate(uses)
    )
