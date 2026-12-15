"""Keep KnowLab staff handoffs separate from author grants and decisions."""

from alembic import op

revision = "20261215_0035"
down_revision = "20261215_0034"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE knowbot_assignment_event (
            operation_id uuid PRIMARY KEY,
            request_id uuid NOT NULL REFERENCES knowbot_request(id),
            item_id uuid NOT NULL,
            stage text NOT NULL
                CHECK (stage IN ('acceptance','incubation','tests','delivery')),
            basis_id uuid NOT NULL,
            source_revision integer NOT NULL CHECK (source_revision > 0),
            revision integer NOT NULL CHECK (revision > 0),
            action text NOT NULL
                CHECK (action IN ('claim','release','recall','revoked')),
            actor_id uuid NOT NULL,
            actor_epoch bigint,
            job text NOT NULL,
            policy_version text NOT NULL,
            reason text NOT NULL,
            occurred_at timestamptz NOT NULL,
            expires_at timestamptz NOT NULL,
            notified_at timestamptz,
            UNIQUE (item_id, revision)
        )
    """)
    op.execute("""
        CREATE INDEX knowbot_assignment_request ON knowbot_assignment_event
            (request_id, item_id, revision DESC)
    """)
    op.execute("""
        CREATE INDEX knowbot_assignment_operator ON knowbot_assignment_event
            (actor_id, job, expires_at) WHERE action='claim'
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM knowbot_assignment_event) THEN
                RAISE EXCEPTION 'Preserve KnowLab assignment history before rollback';
            END IF;
        END $$
    """)
    op.drop_table("knowbot_assignment_event")
