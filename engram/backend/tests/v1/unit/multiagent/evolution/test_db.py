"""L2 PostgreSQL db schema tests - 6 tables + component version v1->v2 + idempotent + L1 preserved."""
from __future__ import annotations

import psycopg
import pytest

from engram.backend.agents.multiagent.evolution.db import (
    L1_SCHEMA_STATEMENTS,
    L2SchemaManager,
)
from engram.backend.agents.runtime.pg_pool import (
    ensure_component_schema,
    get_component_schema_version,
)


def _get_schema_version(pg_pool) -> int:
    with pg_pool.connection() as conn:
        return get_component_schema_version(conn, "multiagent")


def _table_exists(pg_pool, table_name: str) -> bool:
    with pg_pool.connection() as conn:
        row = conn.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = current_schema() AND table_name = %s",
            (table_name,),
        ).fetchone()
        return row is not None


# -- schema migration v1 -> v2 idempotent -------------------------------------


def test_schema_creates_6_tables(pg_pool):
    """L2 schema creates 6 tables."""
    L2SchemaManager(pool=pg_pool)
    assert _table_exists(pg_pool, "evolution_artifacts")
    assert _table_exists(pg_pool, "evolution_experiments")
    assert _table_exists(pg_pool, "l2_metrics")
    assert _table_exists(pg_pool, "specialist_budget_usage")
    assert _table_exists(pg_pool, "budget_warnings")
    assert _table_exists(pg_pool, "l2_blocked_patterns")


def test_user_version_upgraded_to_2(pg_pool):
    """Component schema version upgraded to 2."""
    manager = L2SchemaManager(pool=pg_pool)
    assert _get_schema_version(pg_pool) == manager.schema_version
    assert _get_schema_version(pg_pool) == 2


def test_schema_idempotent_re_run(pg_pool):
    """Re-running on existing v2 schema is no-op (idempotent)."""
    L2SchemaManager(pool=pg_pool)
    L2SchemaManager(pool=pg_pool)
    assert _get_schema_version(pg_pool) == 2
    assert _table_exists(pg_pool, "evolution_artifacts")


def test_schema_preserves_l1_tables(pg_pool):
    """Existing L1 tables (specialist_records / specialist_judgments) preserved."""
    with pg_pool.connection() as conn, conn.transaction():
        ensure_component_schema(conn, "multiagent", 1, L1_SCHEMA_STATEMENTS)
        conn.execute(
            """INSERT INTO specialist_records
                (specialist_name, total_selections, total_invoked,
                 total_completions, total_fallbacks, created_at, last_updated)
                VALUES ('codex', 5, 5, 4, 1, '2026-07-28', '2026-07-28')"""
        )

    L2SchemaManager(pool=pg_pool)

    with pg_pool.connection() as conn:
        row = conn.execute(
            "SELECT specialist_name, total_selections FROM specialist_records "
            "WHERE specialist_name = 'codex'"
        ).fetchone()
    assert row is not None
    assert row[0] == "codex"
    assert row[1] == 5
    assert _get_schema_version(pg_pool) == 2


def test_schema_version_property():
    """L2SchemaManager.schema_version returns 2."""
    manager = L2SchemaManager.__new__(L2SchemaManager)
    assert L2SchemaManager.schema_version.fget(manager) == 2


# -- index created ------------------------------------------------------------


def test_indexes_created(pg_pool):
    """Required indexes created."""
    L2SchemaManager(pool=pg_pool)

    with pg_pool.connection() as conn:
        indexes = conn.execute(
            "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema()"
        ).fetchall()
    index_names = {r[0] for r in indexes}

    assert "idx_evo_exp_artifact" in index_names
    assert "idx_l2_metrics_event_type" in index_names
    assert "idx_l2_metrics_timestamp" in index_names
    assert "idx_budget_warnings_name_date" in index_names


# -- UNIQUE constraint --------------------------------------------------------


def test_evolution_artifacts_unique_constraint(pg_pool):
    """evolution_artifacts UNIQUE(artifact_type, template_id, version)."""
    L2SchemaManager(pool=pg_pool)

    with pg_pool.connection() as conn:
        with conn.transaction():
            conn.execute(
                """INSERT INTO evolution_artifacts
                    (artifact_id, artifact_type, version, template_id,
                     payload_json, artifact_hash, rationale, created_at, is_active)
                    VALUES ('a1', 'context_summary', 'v1', 'default', '{}', 'h1', '', 'now', 0)"""
            )
        with pytest.raises(psycopg.errors.UniqueViolation):
            with conn.transaction():
                conn.execute(
                    """INSERT INTO evolution_artifacts
                        (artifact_id, artifact_type, version, template_id,
                         payload_json, artifact_hash, rationale, created_at, is_active)
                        VALUES ('a2', 'context_summary', 'v1', 'default', '{}', 'h2', '', 'now', 0)"""
                )


def test_specialist_budget_usage_primary_key(pg_pool):
    """specialist_budget_usage PRIMARY KEY (specialist_name, date)."""
    L2SchemaManager(pool=pg_pool)

    with pg_pool.connection() as conn:
        with conn.transaction():
            conn.execute(
                """INSERT INTO specialist_budget_usage
                    (specialist_name, date, tokens_used, cost_usd_used,
                     calls_used, last_updated)
                    VALUES ('codex', '2026-07-28', 100, 0.5, 1, 'now')"""
            )
        with pytest.raises(psycopg.errors.UniqueViolation):
            with conn.transaction():
                conn.execute(
                    """INSERT INTO specialist_budget_usage
                        (specialist_name, date, tokens_used, cost_usd_used,
                         calls_used, last_updated)
                        VALUES ('codex', '2026-07-28', 200, 1.0, 2, 'now')"""
                )
