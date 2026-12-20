"""A tool keeps the candidate reference and its adoption. The center owns code."""

from alembic import op

revision = "20261220_0038"
down_revision = "20261217_0037"


def upgrade():
    op.execute("""
        CREATE TABLE knowbot_tool_candidate (
            draft_id uuid PRIMARY KEY,
            workdraft_id uuid NOT NULL
                REFERENCES knowbot_workdraft(id) ON DELETE RESTRICT,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            state text NOT NULL,
            operation_id uuid UNIQUE,
            intent jsonb,
            registered jsonb,
            bound_revision integer,
            CHECK (state IN ('editing','discarded','registering',
                'registered','bound','released')),
            CHECK ((operation_id IS NOT NULL)=(state NOT IN ('editing','discarded'))),
            CHECK ((intent IS NOT NULL)=(operation_id IS NOT NULL)
                AND jsonb_typeof(intent)='object'),
            CHECK ((registered IS NOT NULL)=(state IN ('registered','bound','released'))
                    AND jsonb_typeof(registered)='object'),
            CHECK ((bound_revision IS NOT NULL)=(state='bound') AND bound_revision>0)
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX uq_tool_candidate_open
        ON knowbot_tool_candidate(workdraft_id)
        WHERE state IN ('editing','registering','registered')
    """)


def downgrade():
    op.execute("LOCK TABLE knowbot_tool_candidate IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM knowbot_tool_candidate)
        THEN RAISE EXCEPTION 'Preserve workshop adoption and binding records';
        END IF;
    END $$""")
    op.drop_table("knowbot_tool_candidate")
