"""BudgetGuard — per-specialist budget 三维度记账 + per-day UTC 0 重置 + 超限 fallback lead（R5）。

设计（42 文档 §7.9 + spec.md BudgetGuard Requirement + R5）:
- check_and_record：三维度记账（token + cost_usd + 调用次数），cost_usd 主触发
- get_today_usage：per-day UTC 0 点重置（R5.3）
- 80% 预警写 metrics（不主动通知 LLM，R5.5）
- 超限 fallback 到 lead（通过 tool 返 BudgetExceeded JSON，不污染 system prompt，INV-10/INV-32）
- 持久化 PostgreSQL（specialist_budget_usage + budget_warnings 表，复用共享连接池）
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from engram.backend.agents.journal.events import utc_now_iso
from engram.backend.agents.multiagent.evolution.db import ensure_multiagent_schema
from engram.backend.agents.multiagent.evolution.types import (
    BudgetCheckResult,
    BudgetRemaining,
    CostRecord,
)
from engram.backend.agents.runtime.pg_pool import resolve_pg_pool

if TYPE_CHECKING:
    from psycopg_pool import ConnectionPool


@dataclass(frozen=True)
class BudgetLimit:
    """per-specialist 单日 budget 上限（R5.1 默认值）."""

    per_day_tokens: int = 200000
    per_day_cost_usd: float = 20.0
    per_day_calls: int = 50


def _utc_date_str() -> str:
    """UTC 日期字符串 'YYYY-MM-DD'（per-day 重置 key，R5.3）."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


class BudgetGuard:
    """per-specialist budget 三维度记账 + per-day 重置 + 超限 fallback lead（PostgreSQL）."""

    def __init__(
        self,
        dsn: str | None = None,
        limits: dict[str, BudgetLimit] | None = None,
        warning_threshold: float = 0.8,
        *,
        pool: ConnectionPool | None = None,
        min_size: int = 1,
        max_size: int = 5,
    ) -> None:
        self._limits = limits or {}
        self._warning_threshold = warning_threshold
        self._pool, self._owns_pool = resolve_pg_pool(
            dsn, pool=pool, min_size=min_size, max_size=max_size,
        )
        try:
            with self._pool.connection() as conn:
                ensure_multiagent_schema(conn)
        except Exception:
            if self._owns_pool:
                self._pool.close()
            raise

    def close(self) -> None:
        if self._owns_pool:
            self._pool.close()

    def _get_limit(self, specialist_name: str) -> BudgetLimit:
        return self._limits.get(specialist_name, BudgetLimit())

    def check_and_record(
        self,
        specialist_name: str,
        cost: CostRecord,
    ) -> BudgetCheckResult:
        """Check + record (3 dimensions, cost_usd primary trigger)."""
        limit = self._get_limit(specialist_name)
        date_str = _utc_date_str()
        now = utc_now_iso()

        with self._pool.connection() as conn, conn.transaction():
            row = conn.execute(
                """
                SELECT tokens_used, cost_usd_used, calls_used
                FROM specialist_budget_usage
                WHERE specialist_name = %s AND date = %s
                """,
                (specialist_name, date_str),
            ).fetchone()
            current_tokens = int(row[0]) if row else 0
            current_cost = float(row[1]) if row else 0.0
            current_calls = int(row[2]) if row else 0

            new_tokens = current_tokens + cost.tokens
            new_cost = current_cost + cost.cost_usd
            new_calls = current_calls + cost.calls

            conn.execute(
                """
                INSERT INTO specialist_budget_usage
                    (specialist_name, date, tokens_used, cost_usd_used,
                     calls_used, last_updated)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (specialist_name, date) DO UPDATE SET
                    tokens_used = EXCLUDED.tokens_used,
                    cost_usd_used = EXCLUDED.cost_usd_used,
                    calls_used = EXCLUDED.calls_used,
                    last_updated = EXCLUDED.last_updated
                """,
                (specialist_name, date_str, new_tokens, new_cost, new_calls, now),
            )

            reason: str | None = None
            if new_cost > limit.per_day_cost_usd:
                reason = "daily_cost_exceeded"
            elif new_tokens > limit.per_day_tokens:
                reason = "daily_tokens_exceeded"
            elif new_calls > limit.per_day_calls:
                reason = "daily_calls_exceeded"

            old_pct = current_cost / limit.per_day_cost_usd if limit.per_day_cost_usd > 0 else 0.0
            new_pct = new_cost / limit.per_day_cost_usd if limit.per_day_cost_usd > 0 else 0.0
            if old_pct < self._warning_threshold <= new_pct and reason is None:
                warning_id = f"warn_{specialist_name}_{date_str}_{int(new_pct * 100)}"
                conn.execute(
                    """
                    INSERT INTO budget_warnings
                        (warning_id, specialist_name, date, warning_type, detail, timestamp)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (warning_id) DO NOTHING
                    """,
                    (
                        warning_id,
                        specialist_name,
                        date_str,
                        "approaching_80_percent",
                        f"cost_usd {new_pct:.0%} of limit",
                        now,
                    ),
                )

        if reason is not None:
            return BudgetCheckResult(
                allowed=False,
                specialist_name=specialist_name,
                reason=reason,
                remaining=BudgetRemaining(
                    tokens=max(0, limit.per_day_tokens - new_tokens),
                    cost_usd=max(0.0, limit.per_day_cost_usd - new_cost),
                    calls=max(0, limit.per_day_calls - new_calls),
                ),
                fallback_target="lead",
            )

        return BudgetCheckResult(
            allowed=True,
            specialist_name=specialist_name,
            reason=None,
            remaining=BudgetRemaining(
                tokens=max(0, limit.per_day_tokens - new_tokens),
                cost_usd=max(0.0, limit.per_day_cost_usd - new_cost),
                calls=max(0, limit.per_day_calls - new_calls),
            ),
            fallback_target="lead",
        )

    def get_today_usage(self, specialist_name: str) -> dict[str, Any]:
        """Per-day UTC 0 reset (R5.3)."""
        date_str = _utc_date_str()
        with self._pool.connection() as conn:
            row = conn.execute(
                """
                SELECT tokens_used, cost_usd_used, calls_used
                FROM specialist_budget_usage
                WHERE specialist_name = %s AND date = %s
                """,
                (specialist_name, date_str),
            ).fetchone()
        if row is None:
            return {"tokens_used": 0, "cost_usd_used": 0.0, "calls_used": 0}
        return {
            "tokens_used": int(row[0]),
            "cost_usd_used": float(row[1]),
            "calls_used": int(row[2]),
        }

    def fallback_target(self, specialist_name: str) -> str:
        """Over-limit fallback target fixed 'lead'."""
        return "lead"

    def get_warnings(self, specialist_name: str, date_str: str | None = None) -> list[dict[str, Any]]:
        """Query 80% warning records."""
        date_str = date_str or _utc_date_str()
        with self._pool.connection() as conn:
            rows = conn.execute(
                """
                SELECT warning_id, warning_type, detail, timestamp
                FROM budget_warnings
                WHERE specialist_name = %s AND date = %s
                ORDER BY timestamp DESC
                """,
                (specialist_name, date_str),
            ).fetchall()
        return [
            {
                "warning_id": r[0],
                "warning_type": r[1],
                "detail": r[2] or "",
                "timestamp": r[3],
            }
            for r in rows
        ]
