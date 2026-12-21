"""Project draft headings only after matching the current studio binding."""

from sqlalchemy import text

from app.domain.knowbots.formal_method_admission import (
    ProgramDraftInventory,
    ProgramDraftLink,
)


async def referencing_drafts(session, subject, source_id, version, digest, after):
    # Use the same active-first selection as Studio. Count and fingerprint the
    # entire set in the page's statement snapshot, before applying the cursor.
    row = (
        await session.execute(
            text("""
        WITH target AS (
            SELECT jsonb_build_object(
                'kind', 'registered_script', 'source', CAST(:source AS text),
                'version', CAST(:version AS text), 'digest', CAST(:digest AS text)
            ) AS pin
        ), matching AS (
        SELECT m.id AS method_id,d.id AS workdraft_id, d.revision,
               left(coalesce(d.draft_contract->>'title',''),160) AS title
        FROM knowbot_method m
        CROSS JOIN target t
        CROSS JOIN LATERAL (
            SELECT w.id,w.owner_subject,w.draft_contract,w.revision,w.body
            FROM knowbot_workdraft w
            WHERE w.method_id=m.id
            ORDER BY (w.draft_contract IS NOT NULL) DESC,w.updated_at DESC,w.id LIMIT 1
        ) d
        WHERE m.owner_subject=:owner AND d.owner_subject=:owner
          AND d.draft_contract->>'method_kind'='tool'
          AND d.draft_contract#>>'{procedure,kind}'='direct'
          AND d.draft_contract#>'{procedure,implementation}' @> t.pin
          AND coalesce(d.body#>'{formal_method,source}',
                       d.body#>'{studio_binding,source}') @> t.pin
        ), page AS (
            SELECT method_id,revision,title FROM matching
            WHERE CAST(:after AS uuid) IS NULL OR method_id>:after
            ORDER BY method_id LIMIT 13
        )
        SELECT count(*) AS total,
            encode(sha256(convert_to(coalesce(string_agg(
                concat(method_id,':',workdraft_id,':',revision),',' ORDER BY method_id
            ),''),'UTF8')),'hex') AS fingerprint,
            (SELECT jsonb_agg(page ORDER BY method_id) FROM page) AS links
        FROM matching
        """),
            dict(
                owner=subject,
                source=str(source_id),
                version=str(version),
                digest=digest,
                after=after,
            ),
        )
    ).one()
    return (
        ProgramDraftInventory(total=row.total, fingerprint=row.fingerprint),
        tuple(ProgramDraftLink.model_validate(link) for link in row.links or ()),
    )
