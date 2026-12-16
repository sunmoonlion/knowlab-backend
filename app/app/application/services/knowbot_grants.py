"""授权与自助受理单的两个小件，申请服务与切换服务共用（避免两边互相导入）。"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime

from app.application.errors.exceptions import (
    AppException,
    ConcurrencyConflictError,
    ServiceUnavailableError,
)
from app.application.ports.knowbots import (
    AcceptanceRecord,
    DeliveryRecord,
    GrantRecord,
    KnowbaseDeliveryClient,
)
from app.domain.knowbots.platform_grants import live

SELF_ACCEPTOR = "system:self-service"


def live_incubation(grants: Sequence[GrantRecord], now: datetime) -> GrantRecord | None:
    """这个名称还有效的孵化授权（pending 或 active、没过期）。"""
    return next(
        (
            g
            for g in grants
            if g.kind == "incubate" and live(g.status, g.expires_at, now)
        ),
        None,
    )


def self_acceptance(
    request_id: uuid.UUID, version: int, now: datetime
) -> AcceptanceRecord:
    """选自助时自动记的「自助（不受理）」（SDD 0046 第二节）。"""
    return AcceptanceRecord(
        request_id=request_id,
        version=version,
        accepted=True,
        checks={},
        reason=None,
        decided_by=SELF_ACCEPTOR,
        decided_at=now,
        kind="self",
    )


def reviewing(delivery: DeliveryRecord) -> bool:
    """仅判断本地是否在审。实际访问还要核实 KnowBase 的本人决定。"""
    return delivery.status == "reviewing" and delivery.consent_ended_at is None


async def process_live(
    client: KnowbaseDeliveryClient | None,
    delivery: DeliveryRecord,
    owner: str,
    kind: str,
) -> bool | None:
    """True 全部有效，False 已结束，None 来源或范围待核，禁止按撤回结案。"""
    if not reviewing(delivery) or (
        kind == "rerun"
        and (not delivery.needs_rerun or delivery.consents.get("rerun_ended_at"))
    ):
        return False
    expected = delivery.consents.get(kind)
    if (
        not client
        or owner != delivery.submitted_by
        or type(expected) is not int
        or expected <= 0
    ):
        return None
    try:
        live = await client.platform_consent_live(
            subject=owner, kind=kind, ref=str(delivery.id)
        )
    except AppException:
        return None
    if type(live) is not int or live not in (0, expected):
        return None
    return live == expected


async def require_process(
    client: KnowbaseDeliveryClient | None,
    delivery: DeliveryRecord,
    owner: str,
    *,
    rerun: bool = False,
) -> None:
    for kind in ("review", "rerun") if rerun else ("review",):
        live = await process_live(client, delivery, owner, kind)
        if live is None:
            raise ServiceUnavailableError(
                "Could not verify delivery authorization", code="consent_unavailable"
            )
        if not live:
            raise ConcurrencyConflictError(
                "Delivery authorization has ended", code="consent_ended"
            )
