"""Durable tenant analysis subscriptions and scheduled jobs.

Revision ID: 0007_research
Revises: 0006_research
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0007_research"
down_revision: str | Sequence[str] | None = "0006_research"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


SQLITE_STATEMENTS = (
    """
    ALTER TABLE analysis_module_selections
    ADD COLUMN selection_revision INTEGER NOT NULL DEFAULT 1
    """,
    """
    ALTER TABLE analysis_module_selections
    ADD COLUMN next_run_at TEXT
    """,
    """
    CREATE TABLE analysis_subscription_jobs (
        job_id TEXT PRIMARY KEY,
        idempotency_key TEXT NOT NULL UNIQUE,
        tenant_id TEXT NOT NULL,
        user_key TEXT NOT NULL,
        module_key TEXT NOT NULL,
        module_version TEXT NOT NULL,
        selection_revision INTEGER NOT NULL,
        scheduled_for TEXT NOT NULL,
        context_json TEXT NOT NULL,
        context_sha256 TEXT NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY (module_key, module_version)
            REFERENCES analysis_module_definitions (
                module_key, module_version
            )
    )
    """,
    """
    CREATE INDEX idx_analysis_subscription_jobs_audience
    ON analysis_subscription_jobs (
        tenant_id, user_key, scheduled_for DESC
    )
    """,
    """
    CREATE TRIGGER immutable_analysis_subscription_jobs_update
    BEFORE UPDATE ON analysis_subscription_jobs
    BEGIN
        SELECT RAISE(ABORT, 'analysis_subscription_jobs is immutable');
    END
    """,
    """
    CREATE TRIGGER immutable_analysis_subscription_jobs_delete
    BEFORE DELETE ON analysis_subscription_jobs
    BEGIN
        SELECT RAISE(ABORT, 'analysis_subscription_jobs is immutable');
    END
    """,
)

POSTGRESQL_STATEMENTS = (
    """
    ALTER TABLE research.analysis_module_selections
    ADD COLUMN IF NOT EXISTS selection_revision INTEGER NOT NULL DEFAULT 1
    """,
    """
    ALTER TABLE research.analysis_module_selections
    ADD COLUMN IF NOT EXISTS next_run_at TIMESTAMPTZ
    """,
    """
    CREATE TABLE IF NOT EXISTS research.analysis_subscription_jobs (
        job_id UUID PRIMARY KEY,
        idempotency_key TEXT NOT NULL UNIQUE,
        tenant_id UUID NOT NULL,
        user_key TEXT NOT NULL,
        module_key TEXT NOT NULL,
        module_version TEXT NOT NULL,
        selection_revision INTEGER NOT NULL,
        scheduled_for TIMESTAMPTZ NOT NULL,
        context_json JSONB NOT NULL,
        context_sha256 TEXT NOT NULL
            CHECK (context_sha256 ~ '^[0-9a-f]{64}$'),
        created_at TIMESTAMPTZ NOT NULL,
        FOREIGN KEY (module_key, module_version)
            REFERENCES research.analysis_module_definitions (
                module_key, module_version
            ),
        CHECK (jsonb_typeof(context_json) = 'object')
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_analysis_subscription_jobs_audience
    ON research.analysis_subscription_jobs (
        tenant_id, user_key, scheduled_for DESC
    )
    """,
    """
    DROP TRIGGER IF EXISTS immutable_analysis_subscription_jobs
    ON research.analysis_subscription_jobs
    """,
    """
    CREATE TRIGGER immutable_analysis_subscription_jobs
    BEFORE UPDATE OR DELETE ON research.analysis_subscription_jobs
    FOR EACH ROW EXECUTE FUNCTION research.reject_immutable_change()
    """,
)


def upgrade() -> None:
    statements = (
        POSTGRESQL_STATEMENTS
        if op.get_bind().dialect.name == "postgresql"
        else SQLITE_STATEMENTS
    )
    for statement in statements:
        op.execute(statement)


def downgrade() -> None:
    raise RuntimeError(
        "Analysis subscription jobs are immutable evidence. "
        "Restore the verified pre-migration backup instead."
    )
