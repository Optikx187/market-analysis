"""Immutable multi-horizon recommendation records.

Revision ID: 0006_research
Revises: 0005_research
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0006_research"
down_revision: str | Sequence[str] | None = "0005_research"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


SQLITE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS recommendation_records (
        recommendation_id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL UNIQUE,
        tenant_id TEXT NOT NULL,
        user_key TEXT NOT NULL,
        module_key TEXT NOT NULL,
        module_version TEXT NOT NULL,
        strategy_version TEXT NOT NULL,
        ticker TEXT NOT NULL,
        asset_type TEXT NOT NULL,
        horizon TEXT NOT NULL,
        action TEXT NOT NULL
            CHECK (action IN ('BUY', 'SELL', 'HOLD', 'WATCH')),
        generated_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        record_json TEXT NOT NULL,
        record_sha256 TEXT NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY (run_id) REFERENCES analysis_module_runs (run_id),
        FOREIGN KEY (module_key, module_version)
            REFERENCES analysis_module_definitions (
                module_key, module_version
            )
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_recommendations_current
    ON recommendation_records (
        tenant_id, user_key, ticker, horizon, generated_at DESC
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS immutable_recommendation_records_update
    BEFORE UPDATE ON recommendation_records
    BEGIN
        SELECT RAISE(ABORT, 'recommendation_records is immutable');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS immutable_recommendation_records_delete
    BEFORE DELETE ON recommendation_records
    BEGIN
        SELECT RAISE(ABORT, 'recommendation_records is immutable');
    END
    """,
)

POSTGRESQL_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS research.recommendation_records (
        recommendation_id UUID PRIMARY KEY,
        run_id UUID NOT NULL UNIQUE
            REFERENCES research.analysis_module_runs (run_id),
        tenant_id UUID NOT NULL,
        user_key TEXT NOT NULL,
        module_key TEXT NOT NULL,
        module_version TEXT NOT NULL,
        strategy_version TEXT NOT NULL,
        ticker TEXT NOT NULL,
        asset_type TEXT NOT NULL,
        horizon TEXT NOT NULL,
        action TEXT NOT NULL
            CHECK (action IN ('BUY', 'SELL', 'HOLD', 'WATCH')),
        generated_at TIMESTAMPTZ NOT NULL,
        expires_at TIMESTAMPTZ NOT NULL,
        record_json JSONB NOT NULL,
        record_sha256 TEXT NOT NULL
            CHECK (record_sha256 ~ '^[0-9a-f]{64}$'),
        created_at TIMESTAMPTZ NOT NULL,
        FOREIGN KEY (module_key, module_version)
            REFERENCES research.analysis_module_definitions (
                module_key, module_version
            ),
        CHECK (jsonb_typeof(record_json) = 'object')
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_recommendations_current
    ON research.recommendation_records (
        tenant_id, user_key, ticker, horizon, generated_at DESC
    )
    """,
    """
    DROP TRIGGER IF EXISTS immutable_recommendation_records
    ON research.recommendation_records
    """,
    """
    CREATE TRIGGER immutable_recommendation_records
    BEFORE UPDATE OR DELETE ON research.recommendation_records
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
        "Recommendation evidence is destructive to downgrade. "
        "Restore the verified pre-migration backup instead."
    )
