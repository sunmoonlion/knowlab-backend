"""Keep the verified staff / author basis with the exact claim."""

from alembic import op

revision = "20261215_0036"
down_revision = "20261215_0035"


def upgrade() -> None:
    # Historical claims have no attestation. Keep their original author and
    # require explicit recall / handoff before a new person can read evidence.
    op.execute("""
        ALTER TABLE knowbot_assignment_event
          ADD COLUMN check_id uuid,
          ADD COLUMN pair_revision bigint,
          ADD COLUMN owner_epoch bigint,
          ADD CONSTRAINT lab_conflict_basis CHECK (
            (check_id IS NULL AND pair_revision IS NULL AND owner_epoch IS NULL)
            OR (action = 'claim' AND check_id IS NOT NULL
                AND pair_revision IS NOT NULL AND pair_revision > 0
                AND owner_epoch IS NOT NULL AND owner_epoch > 0)
          ),
          ADD CONSTRAINT lab_unique_check UNIQUE(check_id)
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE knowbot_assignment_event IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM knowbot_assignment_event) THEN
                RAISE EXCEPTION 'Preserve KnowLab conflict and assignment history';
            END IF;
        END $$
    """)
    op.execute("""
        ALTER TABLE knowbot_assignment_event
          DROP CONSTRAINT lab_unique_check, DROP CONSTRAINT lab_conflict_basis,
          DROP COLUMN check_id, DROP COLUMN pair_revision, DROP COLUMN owner_epoch
    """)
