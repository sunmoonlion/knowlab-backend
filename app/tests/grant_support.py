from uuid import UUID

from app.domain.knowbots.platform_grants import GrantWithdrawal


async def revoke(platform, owner, request, kind="incubate"):
    rows = await platform.repo.list_grants([UUID(str(request))])
    grant = next(g for g in reversed(rows) if g.kind == kind)
    impact = await platform.impact(owner, grant.id)
    return await platform.withdraw(
        owner, grant.id, GrantWithdrawal(revision=impact.revision, confirm=True)
    )
