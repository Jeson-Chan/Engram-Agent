"""L3 PostgreSQL db schema + L1 metrics decision log CRUD 单测."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from engram.backend.agents.multiagent.eval.db import L3SchemaManager
from engram.backend.agents.multiagent.eval.types import DecisionLogRecord
from engram.backend.agents.multiagent.evolution.types import FailureCategory
from engram.backend.agents.multiagent.metrics import MultiAgentMetricsStore


def _make_record(
    log_id: str = "log1",
    specialist: str = "codex",
    category: FailureCategory | None = FailureCategory.CONTEXT_INSUFFICIENT,
    timestamp: str = "2026-07-28T12:00:00Z",
) -> DecisionLogRecord:
    return DecisionLogRecord(
        log_id=log_id, specialist_name=specialist, task_id="t1",
        goal="g", success_criteria="sc", failure_category=category,
        success_criteria_met=0, lesson_text="need context", timestamp=timestamp,
    )


class TestL3SchemaManager:
    def test_schema_migration_v2_to_v3(self, pg_pool):
        """schema 迁移 v2→v3（承接 L2 v1→v2）."""
        manager = L3SchemaManager(pool=pg_pool)
        assert manager.schema_version == 3

    def test_idempotent_reinit(self, pg_pool):
        """重复初始化幂等（v3 db 再 init 是 no-op）."""
        L3SchemaManager(pool=pg_pool)
        L3SchemaManager(pool=pg_pool)
        assert L3SchemaManager(pool=pg_pool).schema_version == 3

    def test_l3_tables_created(self, pg_pool):
        """L3 表创建（specialist_decision_log + archive）."""
        L3SchemaManager(pool=pg_pool)
        with pg_pool.connection() as conn:
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = current_schema()"
                ).fetchall()
            }
        assert "specialist_decision_log" in tables
        assert "specialist_decision_log_archive" in tables


class TestMultiAgentMetricsStoreDecisionLog:
    def test_save_and_get(self, pg_pool):
        """save_decision_log + get_decision_logs CRUD."""
        store = MultiAgentMetricsStore(pool=pg_pool)
        store.save_decision_log(_make_record("log1", "codex"))
        logs = store.get_decision_logs("codex", FailureCategory.CONTEXT_INSUFFICIENT, 10)
        assert len(logs) == 1
        assert logs[0].log_id == "log1"
        assert logs[0].specialist_name == "codex"
        assert logs[0].failure_category == FailureCategory.CONTEXT_INSUFFICIENT

    def test_get_filters_by_specialist(self, pg_pool):
        store = MultiAgentMetricsStore(pool=pg_pool)
        store.save_decision_log(_make_record("log1", "codex"))
        store.save_decision_log(_make_record("log2", "claude"))
        logs = store.get_decision_logs("codex", None, 10)
        assert len(logs) == 1
        assert logs[0].specialist_name == "codex"

    def test_get_filters_by_category(self, pg_pool):
        store = MultiAgentMetricsStore(pool=pg_pool)
        store.save_decision_log(_make_record("log1", category=FailureCategory.CONTEXT_INSUFFICIENT))
        store.save_decision_log(_make_record("log2", category=FailureCategory.ABILITY_INSUFFICIENT))
        logs = store.get_decision_logs("codex", FailureCategory.CONTEXT_INSUFFICIENT, 10)
        assert len(logs) == 1
        assert logs[0].failure_category == FailureCategory.CONTEXT_INSUFFICIENT

    def test_archive_expired(self, pg_pool):
        """archive_decision_logs 归档（移到 archive 表 + 删除主表）."""
        now = datetime.now(timezone.utc)
        store = MultiAgentMetricsStore(pool=pg_pool)
        store.save_decision_log(_make_record("old", timestamp=(now - timedelta(days=100)).isoformat()))
        store.save_decision_log(_make_record("new", timestamp=now.isoformat()))
        count = store.archive_decision_logs(retention_days=90)
        assert count == 1
        logs = store.get_decision_logs("codex", None, 10)
        assert len(logs) == 1
        assert logs[0].log_id == "new"

    def test_existing_l1_l2_tables_not_broken(self, pg_pool):
        """既有 L1/L2 表不破坏（specialist_records / evolution_artifacts / l2_metrics）."""
        MultiAgentMetricsStore(pool=pg_pool)
        with pg_pool.connection() as conn:
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = current_schema()"
                ).fetchall()
            }
        assert "specialist_records" in tables  # L1
        assert "evolution_artifacts" in tables  # L2
        assert "l2_metrics" in tables  # L2
        assert "specialist_decision_log" in tables  # L3
