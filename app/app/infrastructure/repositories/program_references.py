"""Project draft headings only after matching the current studio binding."""

from sqlalchemy import text

from app.domain.knowbots.formal_method_admission import ProgramDraftLink


async def referencing_drafts(session, subject, source_id, version, digest, after):
    # Studio opens the latest row per method, including a retirement marker.
    # Choose that row before filtering, so an old binding cannot resurface.
    rows = await session.execute(
        text("""
        WITH target AS (
            SELECT jsonb_build_object(
                'kind', 'registered_script', 'source', CAST(:source AS text),
                'version', CAST(:version AS text), 'digest', CAST(:digest AS text)
            ) AS pin
        )
        SELECT m.id AS method_id, d.revision,
               left(coalesce(d.draft_contract->>'title',''),160) AS title
        FROM knowbot_method m
        CROSS JOIN target t
        CROSS JOIN LATERAL (
            SELECT w.owner_subject,w.draft_contract,w.revision,w.body
            FROM knowbot_workdraft w
            WHERE w.method_id=m.id
            ORDER BY w.updated_at DESC,w.id LIMIT 1
        ) d
        WHERE m.owner_subject=:owner AND d.owner_subject=:owner
          AND (CAST(:after AS uuid) IS NULL OR m.id>:after)
          AND d.draft_contract->>'method_kind'='tool'
          AND d.draft_contract#>>'{procedure,kind}'='direct'
          AND d.draft_contract#>'{procedure,implementation}' @> t.pin
          AND coalesce(d.body#>'{formal_method,source}',
                       d.body#>'{studio_binding,source}') @> t.pin
        ORDER BY m.id LIMIT 13
        """),
        dict(
            owner=subject,
            source=str(source_id),
            version=str(version),
            digest=digest,
            after=after,
        ),
    )
    return tuple(ProgramDraftLink.model_validate(row) for row in rows.mappings())
