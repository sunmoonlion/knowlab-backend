"""Bind a delegated round to its exact grant. Do not infer historical grants."""

from alembic import op

revision = "20261217_0037"
down_revision = "20261215_0036"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE knowbot_incubation
          ADD COLUMN platform_grant_id uuid
            REFERENCES knowbot_platform_grant(id) ON DELETE RESTRICT,
          ADD CONSTRAINT round_grant_mode CHECK (
            platform_grant_id IS NULL OR mode = 'platform'
          )
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE knowbot_incubation IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM knowbot_incubation
                       WHERE platform_grant_id IS NOT NULL)
            THEN RAISE EXCEPTION 'Preserve platform grant receipts';
            END IF;
        END $$
    """)
    op.execute("ALTER TABLE knowbot_incubation DROP COLUMN platform_grant_id")
