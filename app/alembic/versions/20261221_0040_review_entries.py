"""A disclosure grants access to the author's exact pair of program entries."""

from alembic import op

revision = "20261221_0040"
down_revision = "20261221_0039"


def upgrade():
    op.execute("LOCK TABLE knowbot_program_review IN ACCESS EXCLUSIVE MODE")
    # Even a historical disclosure cannot be widened by guessing a default.
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM knowbot_program_review
                   WHERE NOT (original ? 'entry' AND candidate ? 'entry'))
        THEN RAISE EXCEPTION 'Verify original program entries before migration';
        END IF;
    END $$""")
    op.execute("""
        ALTER TABLE knowbot_program_review ADD CONSTRAINT review_entries CHECK (
          original ? 'entry' AND candidate ? 'entry'
          AND jsonb_typeof(original->'entry')='string'
          AND jsonb_typeof(candidate->'entry')='string'
          AND length(btrim(original->>'entry')) BETWEEN 1 AND 200
          AND length(btrim(candidate->>'entry')) BETWEEN 1 AND 200)
    """)


def downgrade():
    op.execute("LOCK TABLE knowbot_program_review IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM knowbot_program_review)
        THEN RAISE EXCEPTION 'Preserve author selections and program proposals';
        END IF;
    END $$""")
    op.drop_constraint("review_entries", "knowbot_program_review", type_="check")
