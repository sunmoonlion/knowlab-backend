"""Authors disclose two exact program interfaces for one accepted mandate."""

from alembic import op

revision = "20261221_0039"
down_revision = "20261220_0038"


def upgrade():
    op.execute("""
        CREATE TABLE knowbot_program_review (
            id uuid PRIMARY KEY,
            sequence bigint GENERATED ALWAYS AS IDENTITY,
            grant_id uuid NOT NULL
                REFERENCES knowbot_platform_grant(id) ON DELETE RESTRICT,
            workdraft_id uuid NOT NULL
                REFERENCES knowbot_workdraft(id) ON DELETE RESTRICT,
            request_version integer NOT NULL CHECK (request_version>0),
            revision integer NOT NULL CHECK (revision>=0),
            deadline timestamptz NOT NULL,
            original jsonb NOT NULL CHECK (jsonb_typeof(original)='object'),
            candidate jsonb NOT NULL CHECK (jsonb_typeof(candidate)='object'),
            granted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            closed_at timestamptz,
            CHECK (original->>'source_id'=candidate->>'source_id'
                   AND original->>'version'<>candidate->>'version')
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX uq_program_review_open
        ON knowbot_program_review(grant_id) WHERE closed_at IS NULL
    """)
    op.execute("""
        CREATE INDEX ix_program_review_latest
        ON knowbot_program_review(grant_id, sequence DESC)
    """)


def downgrade():
    op.execute("LOCK TABLE knowbot_program_review IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM knowbot_program_review)
        THEN RAISE EXCEPTION 'Preserve author disclosures and program proposals';
        END IF;
    END $$""")
    op.drop_table("knowbot_program_review")
