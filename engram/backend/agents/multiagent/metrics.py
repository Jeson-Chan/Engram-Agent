"""MultiAgentMetricsStore — PostgreSQL metrics for specialist orchestration.

设计（spec.md MultiAgentMetricsStore Requirement + design.md §6）:
- 统一连接 PostgreSQL（默认复用共享 ``ConnectionPool``，由 ``ENGRAM_PG_DSN`` 驱动）
- specialist_records 表：name + 4 计数器（selections/invoked/completions/fallbacks）
- specialist_judgments 表：run_id + specialist + success + duration + gap
- specialist_decision_log / archive 表：L3 协作 lessons 累积与归档
- health_check：completion_rate < threshold AND invoked >= min → degraded
- 不进 ThreadState（design.md §2 metrics 分离）
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from engram.backend.agents.journal.events import utc_now_iso
from engram.backend.agents.multiagent.evolution.db import (
    MULTIAGENT_SCHEMA_VERSION,
    ensure_multiagent_schema,
)
from engram.backend.agents.multiagent.redaction import redact_secrets
from engram.backend.agents.runtime.pg_pool import resolve_pg_pool

if TYPE_CHECKING:
    from psycopg_pool import ConnectionPool

_SCHEMA_VERSION = MULTIAGENT_SCHEMA_VERSION


@dataclass(frozen=True)
class SpecialistMetrics:
    """specialist 聚合指标（从 specialist_records 派生）。"""

    specialist_name: str
    total_selections: int
    total_invoked: int
    total_completions: int
    total_fallbacks: int

    @property
    def completion_rate(self) -> float:
        if self.total_invoked == 0:
            return 0.0
        return self.total_completions / self.total_invoked

    @property
    def fallback_rate(self) -> float:
        if self.total_invoked == 0:
            return 0.0
        return self.total_fallbacks / self.total_invoked


@dataclass(frozen=True)
class SpecialistHealth:
    """specialist 健康状态（health_check 输出）。"""

    specialist_name: str
    completion_rate: float
    total_invoked: int
    degraded: bool


class MultiAgentMetricsStore:
    """PostgreSQL metrics store for multi-agent orchestration."""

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
                ensure_multiagent_schema(conn, _SCHEMA_VERSION)
        except Exception:
            if self._owns_pool:
                self._pool.close()
            raise

    def close(self) -> None:
        if self._owns_pool:
            self._pool.close()

    def _upsert_counter(self, specialist_name: str, field: str) -> None:
        now = utc_now_iso()
        with self._pool.connection() as conn, conn.transaction():
            conn.execute(
                f"""
                INSERT INTO specialist_records (specialist_name, {field}, created_at, last_updated)
                VALUES (%s, 1, %s, %s)
                ON CONFLICT (specialist_name) DO UPDATE SET
                    {field} = specialist_records.{field} + 1,
                    last_updated = %s
                """,
                (specialist_name, now, now, now),
            )

    def record_selection(self, specialist_name: str) -> None:
        self._upsert_counter(specialist_name, "total_selections")

    def record_invoked(self, specialist_name: str) -> None:
        self._upsert_counter(specialist_name, "total_invoked")

    def record_completion(self, specialist_name: str) -> None:
        self._upsert_counter(specialist_name, "total_completions")

    def record_fallback(self, specialist_name: str) -> None:
        self._upsert_counter(specialist_name, "total_fallbacks")

    def record_judgment(
        self,
        run_id: str,
        specialist_name: str,
        success: bool,
        duration_seconds: float = 0.0,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cost_usd: float = 0.0,
        failure_category: str | None = None,
        gap_analysis: str = "",
    ) -> None:
        now = utc_now_iso()
        safe_gap = redact_secrets(gap_analysis)
        with self._pool.connection() as conn, conn.transaction():
            conn.execute(
                """
                INSERT INTO specialist_judgments
                    (run_id, specialist_name, success, duration_seconds,
                     prompt_tokens, completion_tokens, cost_usd,
                     failure_category, gap_analysis, ts)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    run_id,
                    specialist_name,
                    int(success),
                    duration_seconds,
                    prompt_tokens,
                    completion_tokens,
                    cost_usd,
                    failure_category,
                    safe_gap,
                    now,
                ),
            )

    def get_metrics(self, specialist_name: str) -> SpecialistMetrics | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                """
                SELECT specialist_name, total_selections, total_invoked,
                       total_completions, total_fallbacks
                FROM specialist_records
                WHERE specialist_name = %s
                """,
                (specialist_name,),
            ).fetchone()
        if row is None:
            return None
        return SpecialistMetrics(
            specialist_name=row[0],
            total_selections=row[1],
            total_invoked=row[2],
            total_completions=row[3],
            total_fallbacks=row[4],
        )

    def get_top_specialists(self, limit: int = 10) -> list[SpecialistMetrics]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                """
                SELECT specialist_name, total_selections, total_invoked,
                       total_completions, total_fallbacks
                FROM specialist_records
                ORDER BY total_invoked DESC LIMIT %s
                """,
                (limit,),
            ).fetchall()
        return [
            SpecialistMetrics(
                specialist_name=r[0],
                total_selections=r[1],
                total_invoked=r[2],
                total_completions=r[3],
                total_fallbacks=r[4],
            )
            for r in rows
        ]

    def health_check(
        self,
        threshold: float = 0.4,
        min_invoked: int = 5,
    ) -> list[SpecialistHealth]:
        """Return degraded specialists (completion_rate < threshold AND invoked >= min)."""
        all_metrics = self.get_top_specialists(limit=100)
        return [
            SpecialistHealth(
                specialist_name=m.specialist_name,
                completion_rate=m.completion_rate,
                total_invoked=m.total_invoked,
                degraded=(m.completion_rate < threshold and m.total_invoked >= min_invoked),
            )
            for m in all_metrics
        ]

    # ── MetricsView Protocol implementation (L2 reads L1 via these methods) ──

    def get_specialist_metrics(
        self, name: str, *, since: float | None = None
    ) -> dict[str, Any] | None:
        """Single specialist aggregated snapshot (JOIN specialist_judgments for cost/latency)."""
        base = self.get_metrics(name)
        if base is None:
            return None
        with self._pool.connection() as conn:
            if since is not None:
                since_str = utc_now_iso()
                rows = conn.execute(
                    """
                    SELECT duration_seconds, prompt_tokens, completion_tokens
                    FROM specialist_judgments
                    WHERE specialist_name = %s AND ts >= %s
                    ORDER BY ts DESC LIMIT 20
                    """,
                    (name, since_str),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT duration_seconds, prompt_tokens, completion_tokens
                    FROM specialist_judgments
                    WHERE specialist_name = %s
                    ORDER BY ts DESC LIMIT 20
                    """,
                    (name,),
                ).fetchall()
        if rows:
            avg_latency = sum(r[0] for r in rows) / len(rows)
            total_tokens = sum(r[1] + r[2] for r in rows)
            avg_cost = total_tokens * 0.00002 / len(rows)
            sample_size = len(rows)
        else:
            avg_latency = 0.0
            avg_cost = 0.0
            sample_size = 0
        return {
            "specialist_name": base.specialist_name,
            "total_selections": base.total_selections,
            "total_invoked": base.total_invoked,
            "total_completions": base.total_completions,
            "total_fallbacks": base.total_fallbacks,
            "completion_rate": base.completion_rate,
            "avg_cost_usd": avg_cost,
            "avg_latency_seconds": avg_latency,
            "sample_size": sample_size,
        }

    def get_global_metrics(self, *, since: float | None = None) -> dict[str, Any]:
        """Global aggregated snapshot across all specialists."""
        all_metrics = self.get_top_specialists(limit=100)
        total_calls = sum(m.total_invoked for m in all_metrics)
        total_selections = sum(m.total_selections for m in all_metrics)
        total_completions = sum(m.total_completions for m in all_metrics)
        total_fallbacks = sum(m.total_fallbacks for m in all_metrics)
        with self._pool.connection() as conn:
            row = conn.execute(
                """
                SELECT AVG(duration_seconds), SUM(prompt_tokens + completion_tokens) * 0.00002
                FROM specialist_judgments
                """
            ).fetchone()
        avg_latency = float(row[0]) if row and row[0] is not None else 0.0
        total_cost = float(row[1]) if row and row[1] is not None else 0.0
        return {
            "total_calls": total_calls,
            "total_cost_usd": total_cost,
            "avg_latency_seconds": avg_latency,
            "total_selections": total_selections,
            "total_completions": total_completions,
            "total_fallbacks": total_fallbacks,
        }

    def get_failure_categories(self, *, since: float | None = None) -> dict[Any, int]:
        """Failure category counts (from specialist_judgments.failure_category)."""
        with self._pool.connection() as conn:
            rows = conn.execute(
                """
                SELECT failure_category, COUNT(*)
                FROM specialist_judgments
                WHERE failure_category IS NOT NULL
                GROUP BY failure_category
                """
            ).fetchall()
        from engram.backend.agents.multiagent.evolution.types import FailureCategory

        result: dict[Any, int] = {}
        for cat_str, count in rows:
            try:
                cat = FailureCategory(cat_str)
                result[cat] = int(count)
            except ValueError:
                continue
        return result

    def get_recent_failures(
        self, *, category: Any, limit: int = 10
    ) -> list[Any]:
        """Recent N failures of a given category."""
        cat_str = category.value if hasattr(category, "value") else str(category)
        with self._pool.connection() as conn:
            rows = conn.execute(
                """
                SELECT specialist_name, gap_analysis, failure_category, ts
                FROM specialist_judgments
                WHERE failure_category = %s
                ORDER BY ts DESC LIMIT %s
                """,
                (cat_str, limit),
            ).fetchall()
        from engram.backend.agents.multiagent.evolution.types import (
            FailureCategory,
            FailureRecord,
        )

        records: list[FailureRecord] = []
        for r in rows:
            try:
                fc = FailureCategory(r[2])
            except ValueError:
                continue
            records.append(FailureRecord(
                specialist_name=r[0],
                goal="",
                success_criteria="",
                failure_category=fc,
                raw_output_tail=r[1] or "",
                timestamp=r[3] or "",
            ))
        return records

    def list_specialists(self) -> list[str]:
        """All specialist names with records."""
        all_metrics = self.get_top_specialists(limit=100)
        return [m.specialist_name for m in all_metrics]

    def save_decision_log(self, record: Any) -> None:
        """Save decision log record (L3 DecisionLogRecord, duck typing)."""
        now = utc_now_iso()
        fc_value = record.failure_category.value if record.failure_category else None
        safe_goal = redact_secrets(record.goal)
        safe_criteria = redact_secrets(record.success_criteria)
        safe_lesson = (
            redact_secrets(record.lesson_text)
            if isinstance(record.lesson_text, str)
            else record.lesson_text
        )
        met = (
            None
            if record.success_criteria_met is None
            else int(record.success_criteria_met)
        )
        with self._pool.connection() as conn, conn.transaction():
            conn.execute(
                """
                INSERT INTO specialist_decision_log
                    (log_id, specialist_name, task_id, goal, success_criteria,
                     failure_category, success_criteria_met, lesson_text, timestamp)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (log_id) DO UPDATE SET
                    specialist_name = EXCLUDED.specialist_name,
                    task_id = EXCLUDED.task_id,
                    goal = EXCLUDED.goal,
                    success_criteria = EXCLUDED.success_criteria,
                    failure_category = EXCLUDED.failure_category,
                    success_criteria_met = EXCLUDED.success_criteria_met,
                    lesson_text = EXCLUDED.lesson_text,
                    timestamp = EXCLUDED.timestamp
                """,
                (
                    record.log_id,
                    record.specialist_name,
                    record.task_id,
                    safe_goal,
                    safe_criteria,
                    fc_value,
                    met,
                    safe_lesson,
                    record.timestamp or now,
                ),
            )

    def get_decision_logs(
        self, specialist_name: str, failure_category: Any | None, limit: int,
    ) -> list[Any]:
        """Query decision logs."""
        from engram.backend.agents.multiagent.eval.types import DecisionLogRecord
        from engram.backend.agents.multiagent.evolution.types import FailureCategory

        with self._pool.connection() as conn:
            if failure_category is not None:
                rows = conn.execute(
                    """
                    SELECT log_id, specialist_name, task_id, goal, success_criteria,
                           failure_category, success_criteria_met, lesson_text, timestamp
                    FROM specialist_decision_log
                    WHERE specialist_name = %s AND failure_category = %s
                    ORDER BY timestamp DESC LIMIT %s
                    """,
                    (specialist_name, failure_category.value, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT log_id, specialist_name, task_id, goal, success_criteria,
                           failure_category, success_criteria_met, lesson_text, timestamp
                    FROM specialist_decision_log
                    WHERE specialist_name = %s
                    ORDER BY timestamp DESC LIMIT %s
                    """,
                    (specialist_name, limit),
                ).fetchall()

        records: list[DecisionLogRecord] = []
        for row in rows:
            fc = FailureCategory(row[5]) if row[5] else None
            records.append(DecisionLogRecord(
                log_id=row[0],
                specialist_name=row[1],
                task_id=row[2],
                goal=row[3],
                success_criteria=row[4],
                failure_category=fc,
                success_criteria_met=row[6],
                lesson_text=row[7],
                timestamp=row[8],
            ))
        return records

    def archive_decision_logs(self, retention_days: int) -> int:
        """Archive expired decision logs (move to archive table + delete main)."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat()
        now = utc_now_iso()
        with self._pool.connection() as conn, conn.transaction():
            rows = conn.execute(
                "SELECT log_id FROM specialist_decision_log WHERE timestamp < %s",
                (cutoff,),
            ).fetchall()
            expired_ids = [row[0] for row in rows]
            if not expired_ids:
                return 0
            placeholders = ",".join(["%s"] * len(expired_ids))
            conn.execute(
                f"""
                INSERT INTO specialist_decision_log_archive
                    (log_id, specialist_name, task_id, goal, success_criteria,
                     failure_category, success_criteria_met, lesson_text, timestamp, archived_at)
                SELECT log_id, specialist_name, task_id, goal, success_criteria,
                       failure_category, success_criteria_met, lesson_text, timestamp, %s
                FROM specialist_decision_log
                WHERE log_id IN ({placeholders})
                ON CONFLICT (log_id) DO NOTHING
                """,
                [now, *expired_ids],
            )
            conn.execute(
                f"DELETE FROM specialist_decision_log WHERE log_id IN ({placeholders})",
                expired_ids,
            )
            return len(expired_ids)


class InMemoryMultiAgentMetricsStore:
    """Lightweight in-memory store for non-DB multiagent unit tests."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: dict[str, dict[str, int]] = {}
        self._judgments: list[dict[str, Any]] = []
        self._decision_logs: dict[str, Any] = {}
        self._decision_logs_archive: dict[str, Any] = {}

    def _inc(self, specialist_name: str, field: str) -> None:
        with self._lock:
            entry = self._records.setdefault(
                specialist_name,
                {
                    "total_selections": 0,
                    "total_invoked": 0,
                    "total_completions": 0,
                    "total_fallbacks": 0,
                },
            )
            entry[field] += 1

    def record_selection(self, specialist_name: str) -> None:
        self._inc(specialist_name, "total_selections")

    def record_invoked(self, specialist_name: str) -> None:
        self._inc(specialist_name, "total_invoked")

    def record_completion(self, specialist_name: str) -> None:
        self._inc(specialist_name, "total_completions")

    def record_fallback(self, specialist_name: str) -> None:
        self._inc(specialist_name, "total_fallbacks")

    def record_judgment(
        self,
        run_id: str,
        specialist_name: str,
        success: bool,
        duration_seconds: float = 0.0,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cost_usd: float = 0.0,
        failure_category: str | None = None,
        gap_analysis: str = "",
    ) -> None:
        with self._lock:
            self._judgments.append({
                "run_id": run_id,
                "specialist_name": specialist_name,
                "success": int(success),
                "duration_seconds": duration_seconds,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "cost_usd": cost_usd,
                "failure_category": failure_category,
                "gap_analysis": redact_secrets(gap_analysis),
                "ts": utc_now_iso(),
            })

    def get_metrics(self, specialist_name: str) -> SpecialistMetrics | None:
        with self._lock:
            entry = self._records.get(specialist_name)
            if entry is None:
                return None
            return SpecialistMetrics(
                specialist_name=specialist_name,
                total_selections=entry["total_selections"],
                total_invoked=entry["total_invoked"],
                total_completions=entry["total_completions"],
                total_fallbacks=entry["total_fallbacks"],
            )

    def get_top_specialists(self, limit: int = 10) -> list[SpecialistMetrics]:
        with self._lock:
            items = [
                SpecialistMetrics(
                    specialist_name=name,
                    total_selections=e["total_selections"],
                    total_invoked=e["total_invoked"],
                    total_completions=e["total_completions"],
                    total_fallbacks=e["total_fallbacks"],
                )
                for name, e in self._records.items()
            ]
        items.sort(key=lambda m: m.total_invoked, reverse=True)
        return items[:limit]

    def health_check(
        self, threshold: float = 0.4, min_invoked: int = 5
    ) -> list[SpecialistHealth]:
        return [
            SpecialistHealth(
                specialist_name=m.specialist_name,
                completion_rate=m.completion_rate,
                total_invoked=m.total_invoked,
                degraded=(m.completion_rate < threshold and m.total_invoked >= min_invoked),
            )
            for m in self.get_top_specialists(limit=100)
        ]

    def get_specialist_metrics(
        self, name: str, *, since: float | None = None
    ) -> dict[str, Any] | None:
        base = self.get_metrics(name)
        if base is None:
            return None
        with self._lock:
            rows = [j for j in self._judgments if j["specialist_name"] == name][-20:]
        avg_latency = sum(r["duration_seconds"] for r in rows) / len(rows) if rows else 0.0
        total_tokens = sum(r["prompt_tokens"] + r["completion_tokens"] for r in rows)
        avg_cost = total_tokens * 0.00002 / len(rows) if rows else 0.0
        return {
            "specialist_name": base.specialist_name,
            "total_selections": base.total_selections,
            "total_invoked": base.total_invoked,
            "total_completions": base.total_completions,
            "total_fallbacks": base.total_fallbacks,
            "completion_rate": base.completion_rate,
            "avg_cost_usd": avg_cost,
            "avg_latency_seconds": avg_latency,
            "sample_size": len(rows),
        }

    def get_global_metrics(self, *, since: float | None = None) -> dict[str, Any]:
        all_metrics = self.get_top_specialists(limit=100)
        with self._lock:
            rows = list(self._judgments)
        avg_latency = sum(r["duration_seconds"] for r in rows) / len(rows) if rows else 0.0
        total_cost = sum(r["prompt_tokens"] + r["completion_tokens"] for r in rows) * 0.00002
        return {
            "total_calls": sum(m.total_invoked for m in all_metrics),
            "total_cost_usd": total_cost,
            "avg_latency_seconds": avg_latency,
            "total_selections": sum(m.total_selections for m in all_metrics),
            "total_completions": sum(m.total_completions for m in all_metrics),
            "total_fallbacks": sum(m.total_fallbacks for m in all_metrics),
        }

    def get_failure_categories(self, *, since: float | None = None) -> dict[Any, int]:
        from engram.backend.agents.multiagent.evolution.types import FailureCategory

        counts: dict[Any, int] = {}
        with self._lock:
            for j in self._judgments:
                cat = j.get("failure_category")
                if not cat:
                    continue
                try:
                    fc = FailureCategory(cat)
                except ValueError:
                    continue
                counts[fc] = counts.get(fc, 0) + 1
        return counts

    def get_recent_failures(self, *, category: Any, limit: int = 10) -> list[Any]:
        from engram.backend.agents.multiagent.evolution.types import (
            FailureCategory,
            FailureRecord,
        )

        cat_str = category.value if hasattr(category, "value") else str(category)
        with self._lock:
            matched = [j for j in self._judgments if j.get("failure_category") == cat_str]
        matched.sort(key=lambda j: j["ts"], reverse=True)
        out: list[FailureRecord] = []
        for r in matched[:limit]:
            try:
                fc = FailureCategory(r["failure_category"])
            except ValueError:
                continue
            out.append(FailureRecord(
                specialist_name=r["specialist_name"],
                goal="",
                success_criteria="",
                failure_category=fc,
                raw_output_tail=r["gap_analysis"] or "",
                timestamp=r["ts"] or "",
            ))
        return out

    def list_specialists(self) -> list[str]:
        return [m.specialist_name for m in self.get_top_specialists(limit=100)]

    def save_decision_log(self, record: Any) -> None:
        from dataclasses import is_dataclass, replace

        safe_goal = redact_secrets(record.goal)
        safe_criteria = redact_secrets(record.success_criteria)
        safe_lesson = (
            redact_secrets(record.lesson_text)
            if isinstance(record.lesson_text, str)
            else record.lesson_text
        )
        stored = (
            replace(
                record,
                goal=safe_goal,
                success_criteria=safe_criteria,
                lesson_text=safe_lesson,
            )
            if is_dataclass(record) and not isinstance(record, type)
            else record
        )
        with self._lock:
            self._decision_logs[record.log_id] = stored

    def get_decision_logs(
        self, specialist_name: str, failure_category: Any | None, limit: int
    ) -> list[Any]:
        with self._lock:
            matched = [
                r for r in self._decision_logs.values()
                if r.specialist_name == specialist_name
                and (failure_category is None or r.failure_category == failure_category)
            ]
        matched.sort(key=lambda r: r.timestamp or "", reverse=True)
        return matched[:limit]

    def archive_decision_logs(self, retention_days: int) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat()
        with self._lock:
            expired = [k for k, v in self._decision_logs.items() if (v.timestamp or "") < cutoff]
            for k in expired:
                self._decision_logs_archive[k] = self._decision_logs.pop(k)
        return len(expired)

    def close(self) -> None:
        return None
