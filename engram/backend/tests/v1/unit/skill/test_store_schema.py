"""PGSkillStore schema + 幂等建表单测。"""
from __future__ import annotations

from engram.backend.agents.runtime.pg_pool import get_component_schema_version
from engram.backend.agents.skill.store import _SCHEMA_VERSION, PGSkillStore


def _tables(conn) -> set[str]:
    rows = conn.execute(
        """
        SELECT table_name FROM information_schema.tables
        WHERE table_schema = current_schema()
        """
    ).fetchall()
    return {r[0] for r in rows}


def _indices(conn) -> set[str]:
    rows = conn.execute(
        """
        SELECT indexname FROM pg_indexes
        WHERE schemaname = current_schema() AND indexname LIKE 'idx_%'
        """
    ).fetchall()
    return {r[0] for r in rows}


def test_schema_creates_tables_indices_and_version(pg_pool):
    store = PGSkillStore(pool=pg_pool)
    try:
        with pg_pool.connection() as conn:
            assert _tables(conn) >= {
                "skill_records",
                "skill_lineage_parents",
                "skill_judgments",
                "skill_evolutions",
                "skill_eval_judgments",
                "task_quality_scores",
                "skill_eval_runs",
            }
            assert _indices(conn) >= {
                "idx_sr_name",
                "idx_sr_active",
                "idx_sj_skill",
                "idx_sj_run",
                "idx_se_skill",
                "idx_sej_skill",
                "idx_tqs_task",
                "idx_ser_layer",
            }
            assert get_component_schema_version(conn, "skill") == _SCHEMA_VERSION
    finally:
        store.close()


def test_schema_init_idempotent(pg_pool):
    s1 = PGSkillStore(pool=pg_pool)
    s1.close()
    s2 = PGSkillStore(pool=pg_pool)
    try:
        with pg_pool.connection() as conn:
            assert get_component_schema_version(conn, "skill") == _SCHEMA_VERSION
            assert _tables(conn) >= {"skill_records", "skill_lineage_parents", "skill_judgments"}
    finally:
        s2.close()


def test_skill_records_columns_no_content(pg_pool):
    store = PGSkillStore(pool=pg_pool)
    try:
        with pg_pool.connection() as conn:
            cols = {
                r[0]
                for r in conn.execute(
                    """
                    SELECT column_name FROM information_schema.columns
                    WHERE table_schema = current_schema() AND table_name = 'skill_records'
                    """
                ).fetchall()
            }
        for c in (
            "skill_id", "name", "path", "content_hash", "is_active",
            "generation", "origin", "total_selections", "total_applied",
            "total_completions", "total_fallbacks", "allowed_tools",
        ):
            assert c in cols
        assert "content" not in cols
        assert "text" not in cols
    finally:
        store.close()
