"""Multi-Agent PostgreSQL schema management (L1 2 tables + L2 6 tables + L3 2 tables).

Unified under ``ensure_component_schema(..., component="multiagent", ...)`` on the
shared PostgreSQL database (``ENGRAM_PG_DSN``).
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from engram.backend.agents.runtime.pg_pool import (
    ensure_component_schema,
    resolve_pg_pool,
)

if TYPE_CHECKING:
    from psycopg_pool import ConnectionPool

L1_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS specialist_records (
        specialist_name     TEXT PRIMARY KEY,
        total_selections    INTEGER NOT NULL DEFAULT 0,
        total_invoked       INTEGER NOT NULL DEFAULT 0,
        total_completions   INTEGER NOT NULL DEFAULT 0,
        total_fallbacks     INTEGER NOT NULL DEFAULT 0,
        failure_category    TEXT,
        created_at          TEXT NOT NULL,
        last_updated        TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS specialist_judgments (
        id                  BIGSERIAL PRIMARY KEY,
        run_id              TEXT NOT NULL,
        specialist_name     TEXT NOT NULL,
        success             INTEGER NOT NULL DEFAULT 0,
        duration_seconds    DOUBLE PRECISION NOT NULL DEFAULT 0.0,
        prompt_tokens       INTEGER NOT NULL DEFAULT 0,
        completion_tokens   INTEGER NOT NULL DEFAULT 0,
        cost_usd            DOUBLE PRECISION NOT NULL DEFAULT 0.0,
        failure_category    TEXT,
        gap_analysis        TEXT NOT NULL DEFAULT '',
        ts                  TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ma_sj_name ON specialist_judgments(specialist_name)",
    "CREATE INDEX IF NOT EXISTS idx_ma_sj_run  ON specialist_judgments(run_id)",
)

L2_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS evolution_artifacts (
        artifact_id     TEXT PRIMARY KEY,
        artifact_type   TEXT NOT NULL,
        version         TEXT NOT NULL,
        template_id     TEXT NOT NULL,
        payload_json    TEXT NOT NULL,
        artifact_hash   TEXT NOT NULL,
        rationale       TEXT,
        created_at      TEXT NOT NULL,
        is_active       INTEGER DEFAULT 0,
        UNIQUE(artifact_type, template_id, version)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS evolution_experiments (
        experiment_id    TEXT PRIMARY KEY,
        artifact_id      TEXT NOT NULL REFERENCES evolution_artifacts(artifact_id),
        from_artifact_id TEXT,
        trigger_source   TEXT NOT NULL,
        trigger_detail   TEXT,
        eval_method      TEXT,
        eval_result_json TEXT,
        decision         TEXT NOT NULL,
        timestamp        TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_evo_exp_artifact ON evolution_experiments(artifact_id)",
    """
    CREATE TABLE IF NOT EXISTS l2_metrics (
        metric_id    TEXT PRIMARY KEY,
        event_type   TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        timestamp    TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_l2_metrics_event_type ON l2_metrics(event_type)",
    "CREATE INDEX IF NOT EXISTS idx_l2_metrics_timestamp ON l2_metrics(timestamp)",
    """
    CREATE TABLE IF NOT EXISTS specialist_budget_usage (
        specialist_name TEXT NOT NULL,
        date            TEXT NOT NULL,
        tokens_used     INTEGER DEFAULT 0,
        cost_usd_used   DOUBLE PRECISION DEFAULT 0.0,
        calls_used      INTEGER DEFAULT 0,
        last_updated    TEXT NOT NULL,
        PRIMARY KEY (specialist_name, date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS budget_warnings (
        warning_id      TEXT PRIMARY KEY,
        specialist_name TEXT NOT NULL,
        date            TEXT NOT NULL,
        warning_type    TEXT NOT NULL,
        detail          TEXT,
        timestamp       TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_budget_warnings_name_date ON budget_warnings(specialist_name, date)",
    """
    CREATE TABLE IF NOT EXISTS l2_blocked_patterns (
        blocked_id       TEXT PRIMARY KEY,
        blocked_type     TEXT NOT NULL,
        pattern_key      TEXT NOT NULL,
        reason           TEXT,
        blocked_at       TEXT NOT NULL,
        auto_release_at  TEXT NOT NULL,
        released         INTEGER DEFAULT 0
    )
    """,
)

L3_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS specialist_decision_log (
        log_id                  TEXT PRIMARY KEY,
        specialist_name         TEXT NOT NULL,
        task_id                 TEXT NOT NULL,
        goal                    TEXT NOT NULL,
        success_criteria        TEXT NOT NULL,
        failure_category        TEXT,
        success_criteria_met    INTEGER,
        lesson_text             TEXT,
        timestamp               TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_decision_log_specialist ON specialist_decision_log(specialist_name, timestamp)",
    "CREATE INDEX IF NOT EXISTS idx_decision_log_category ON specialist_decision_log(failure_category, timestamp)",
    """
    CREATE TABLE IF NOT EXISTS specialist_decision_log_archive (
        log_id                  TEXT PRIMARY KEY,
        specialist_name         TEXT NOT NULL,
        task_id                 TEXT NOT NULL,
        goal                    TEXT NOT NULL,
        success_criteria        TEXT NOT NULL,
        failure_category        TEXT,
        success_criteria_met    INTEGER,
        lesson_text             TEXT,
        timestamp               TEXT NOT NULL,
        archived_at             TEXT NOT NULL
    )
    """,
)

MULTIAGENT_SCHEMA_STATEMENTS: tuple[str, ...] = (
    *L1_SCHEMA_STATEMENTS,
    *L2_SCHEMA_STATEMENTS,
    *L3_SCHEMA_STATEMENTS,
)

_L2_SCHEMA_VERSION = 2
MULTIAGENT_SCHEMA_VERSION = 3


def ensure_multiagent_schema(conn: Any, target_version: int = MULTIAGENT_SCHEMA_VERSION) -> int:
    """Idempotently ensure all 10 multi-agent PostgreSQL tables exist."""
    return ensure_component_schema(
        conn,
        "multiagent",
        target_version,
        MULTIAGENT_SCHEMA_STATEMENTS,
    )


class L2SchemaManager:
    """L2 PostgreSQL schema manager (6 L2 tables + L1 preservation, idempotent)."""

    def __init__(
        self,
        dsn: str | None = None,
        *,
        pool: ConnectionPool | None = None,
        min_size: int = 1,
        max_size: int = 5,
    ) -> None:
        self._pool, self._owns_pool = resolve_pg_pool(
            dsn, pool=pool, min_size=min_size, max_size=max_size,
        )
        try:
            with self._pool.connection() as conn:
                ensure_component_schema(
                    conn,
                    "multiagent",
                    _L2_SCHEMA_VERSION,
                    (*L1_SCHEMA_STATEMENTS, *L2_SCHEMA_STATEMENTS),
                )
        except Exception:
            if self._owns_pool:
                self._pool.close()
            raise

    @property
    def schema_version(self) -> int:
        return _L2_SCHEMA_VERSION

    def close(self) -> None:
        if self._owns_pool:
            self._pool.close()
