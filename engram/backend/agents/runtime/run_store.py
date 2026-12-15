"""统一 RunStore 协议、内存测试实现与 PostgreSQL 工厂。

生产环境统一使用 ``PGRunStore``（通过 ``ENGRAM_PG_DSN`` 连接 PostgreSQL）；
``InMemoryRunStore`` 仅供无数据库的网关/路由层单测显式注入使用。
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from engram.backend.agents.journal.events import utc_now_iso
from engram.backend.agents.runtime.pg_pool import pg_dsn_from_env, require_pg_dsn

if TYPE_CHECKING:
    from psycopg_pool import ConnectionPool


@runtime_checkable
class RunStore(Protocol):
    """运行记录持久层统一协议。"""

    def upsert(self, record: dict[str, Any], *, report_path: str | None = None) -> None: ...

    def list_by_thread(self, thread_id: str, limit: int = 50) -> list[dict[str, Any]]: ...

    def get_run(self, run_id: str) -> dict[str, Any] | None: ...

    def mark_stale_running_as_error(self, error: str = "gateway_restarted") -> int: ...

    def close(self) -> None: ...


class InMemoryRunStore:
    """轻量纯内存 RunStore 实现（仅供无数据库路由层单测显式注入）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._runs: dict[str, dict[str, Any]] = {}

    def upsert(self, record: dict[str, Any], *, report_path: str | None = None) -> None:
        run_id = record["run_id"]
        with self._lock:
            existing = self._runs.get(run_id)
            effective_report = (
                report_path
                if report_path is not None
                else (existing.get("report_path") if existing is not None else None)
            )
            self._runs[run_id] = {
                "run_id": run_id,
                "thread_id": record["thread_id"],
                "user_id": record.get("user_id"),
                "status": record.get("status", "pending"),
                "created_at": record.get("created_at", ""),
                "updated_at": record.get("updated_at", ""),
                "started_at": record.get("started_at"),
                "finished_at": record.get("finished_at"),
                "model_name": record.get("model_name"),
                "error": record.get("error"),
                "total_tokens": record.get("total_tokens"),
                "report_path": effective_report,
            }

    def list_by_thread(self, thread_id: str, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            matched = [
                _public_run_dict(r)
                for r in self._runs.values()
                if r.get("thread_id") == thread_id
            ]
        matched.sort(key=lambda r: r.get("created_at") or "", reverse=True)
        return matched[:limit]

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            rec = self._runs.get(run_id)
            return _public_run_dict(rec) if rec is not None else None

    def mark_stale_running_as_error(self, error: str = "gateway_restarted") -> int:
        now = utc_now_iso()
        updated = 0
        with self._lock:
            for rec in self._runs.values():
                if rec.get("status") == "running":
                    rec["status"] = "error"
                    if rec.get("error") is None:
                        rec["error"] = error
                    rec["updated_at"] = now
                    if rec.get("finished_at") is None:
                        rec["finished_at"] = now
                    updated += 1
        return updated

    def close(self) -> None:
        return None


def _public_run_dict(rec: dict[str, Any]) -> dict[str, Any]:
    return {
        "run_id": rec["run_id"],
        "thread_id": rec["thread_id"],
        "user_id": rec.get("user_id"),
        "status": rec.get("status"),
        "created_at": rec.get("created_at"),
        "started_at": rec.get("started_at"),
        "finished_at": rec.get("finished_at"),
        "model_name": rec.get("model_name"),
        "error": rec.get("error"),
        "total_tokens": rec.get("total_tokens"),
        "report_path": rec.get("report_path"),
    }


def runs_pg_dsn_from_env() -> str | None:
    """读取统一的 ``ENGRAM_PG_DSN`` 环境变量。"""
    return pg_dsn_from_env()


def build_run_store(
    pg_dsn: str | None = None,
    *,
    pool: ConnectionPool | None = None,
) -> RunStore:
    """构造 PostgreSQL ``PGRunStore``（未配置 DSN 或连接失败直接抛错）。"""
    from engram.backend.agents.runtime.pg_run_store import PGRunStore

    if pool is not None:
        return PGRunStore(pool=pool)
    return PGRunStore(require_pg_dsn(pg_dsn))
