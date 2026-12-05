"""统一 RunStore 协议与 SQLite 实现（Phase 1 持久层原型抽象）。

统一 `PGRunStore` 与 `SqliteRunStore` 接口，供 `RunManager` 投影写入与 Gateway
查询/启动自愈路径共用：
- 显式配置 PG DSN（`ENGRAM_RUNS_PG_DSN` / `ENGRAM_CHECKPOINT_DSN` / `ENGRAM_PG_DSN`）
  时严格构造 `PGRunStore`；数据库不可达直接抛出异常，绝不静默降级到 SQLite。
- 未配置 PG DSN 时使用本地单写入者 `SqliteRunStore`（默认 `.engram/gateway.db`），
  启用 `PRAGMA busy_timeout=5000`、`PRAGMA journal_mode=DELETE` 与 `PRAGMA user_version`
  版本迁移（升级 DDL 前自动生成 `.bak` 备份）。
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import threading
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from engram.backend.agents.journal.events import utc_now_iso

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parents[4]

# 当前 runs 表 schema 版本（PRAGMA user_version）
SCHEMA_VERSION = 1

_RUNS_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS runs (
    run_id       TEXT PRIMARY KEY,
    thread_id    TEXT NOT NULL,
    user_id      TEXT,
    status       TEXT NOT NULL DEFAULT 'pending',
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    started_at   TEXT,
    finished_at  TEXT,
    model_name   TEXT,
    error        TEXT,
    total_tokens INTEGER,
    metadata     TEXT NOT NULL DEFAULT '{}',
    report_path  TEXT
);
CREATE INDEX IF NOT EXISTS runs_thread_idx ON runs (thread_id, created_at);
"""


@runtime_checkable
class RunStore(Protocol):
    """运行记录持久层统一协议（PG / SQLite 共用）。"""

    def upsert(self, record: dict[str, Any], *, report_path: str | None = None) -> None: ...

    def list_by_thread(self, thread_id: str, limit: int = 50) -> list[dict[str, Any]]: ...

    def get_run(self, run_id: str) -> dict[str, Any] | None: ...

    def mark_stale_running_as_error(self, error: str = "gateway_restarted") -> int: ...

    def close(self) -> None: ...


def _backup_sqlite_file(db_path: Path, from_version: int) -> Path | None:
    """升级 DDL 前自动创建 .bak 备份（仅对已存在且非空的物理文件生效）。"""
    if not db_path.is_file() or db_path.stat().st_size == 0:
        return None
    backup_path = db_path.with_name(f"{db_path.name}.v{from_version}.bak")
    shutil.copy2(db_path, backup_path)
    # 同时保留标准 .bak 副本方便排查
    latest_bak = db_path.with_name(f"{db_path.name}.bak")
    shutil.copy2(db_path, latest_bak)
    logger.info("Backed up SQLite DB before migration: %s -> %s", db_path, backup_path)
    return backup_path


class SqliteRunStore:
    """本地单写入者 SQLite 运行记录持久层。

    遵循单机 SQLite 约束：
    - `PRAGMA busy_timeout=5000`
    - `PRAGMA journal_mode=DELETE`（避免跨挂载 WAL shm 损坏）
    - `PRAGMA user_version` 版本迁移（升级 DDL 前自动生成 `.bak` 备份）
    """

    def __init__(self, path: str | Path) -> None:
        raw_path = str(path)
        self._is_memory = raw_path == ":memory:"
        self._path: Path | None = None if self._is_memory else Path(raw_path)
        if self._path is not None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(raw_path, check_same_thread=False)
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute("PRAGMA journal_mode=DELETE")
        self._migrate_if_needed()

    def _migrate_if_needed(self) -> None:
        with self._lock:
            current_version = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
            has_existing_tables = bool(
                self._conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' LIMIT 1"
                ).fetchone()
            )
            if current_version < SCHEMA_VERSION:
                # 已有物理数据库且版本落后（包含遗留 v0 库或低版本库）→ 升级前备份 .bak
                if self._path is not None and has_existing_tables:
                    self._conn.commit()
                    _backup_sqlite_file(self._path, current_version)
                with self._conn:
                    self._conn.executescript(_RUNS_TABLE_DDL)
                    self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            else:
                # 版本已对齐仍幂等确保表存在
                with self._conn:
                    self._conn.executescript(_RUNS_TABLE_DDL)

    def upsert(self, record: dict[str, Any], *, report_path: str | None = None) -> None:
        with self._lock, self._conn:
            existing_report: str | None = None
            if report_path is None:
                row = self._conn.execute(
                    "SELECT report_path FROM runs WHERE run_id = ?",
                    (record["run_id"],),
                ).fetchone()
                if row is not None:
                    existing_report = row[0]
            effective_report = report_path if report_path is not None else existing_report
            self._conn.execute(
                """
                INSERT INTO runs (
                    run_id, thread_id, user_id, status, created_at,
                    updated_at, started_at, finished_at, model_name,
                    error, total_tokens, metadata, report_path
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    status = excluded.status,
                    updated_at = excluded.updated_at,
                    started_at = excluded.started_at,
                    finished_at = excluded.finished_at,
                    model_name = excluded.model_name,
                    error = excluded.error,
                    total_tokens = excluded.total_tokens,
                    metadata = excluded.metadata,
                    report_path = excluded.report_path
                """,
                (
                    record["run_id"],
                    record["thread_id"],
                    record.get("user_id"),
                    record.get("status", "pending"),
                    record.get("created_at", ""),
                    record.get("updated_at", ""),
                    record.get("started_at"),
                    record.get("finished_at"),
                    record.get("model_name"),
                    record.get("error"),
                    record.get("total_tokens"),
                    json.dumps(record.get("metadata", {}), ensure_ascii=False),
                    effective_report,
                ),
            )

    def list_by_thread(self, thread_id: str, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT run_id, thread_id, user_id, status, created_at, started_at,
                       finished_at, model_name, error, total_tokens, report_path
                FROM runs
                WHERE thread_id = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (thread_id, limit),
            ).fetchall()
        return [_row_to_dict(r) for r in rows]

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT run_id, thread_id, user_id, status, created_at, started_at,
                       finished_at, model_name, error, total_tokens, report_path
                FROM runs
                WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()
        return _row_to_dict(row) if row is not None else None

    def mark_stale_running_as_error(self, error: str = "gateway_restarted") -> int:
        """网关启动自愈：将崩溃遗留的 running/pending 运行统一修正为 error。"""
        now = utc_now_iso()
        with self._lock, self._conn:
            cursor = self._conn.execute(
                """
                UPDATE runs
                SET status = 'error',
                    error = COALESCE(error, ?),
                    updated_at = ?,
                    finished_at = COALESCE(finished_at, ?)
                WHERE status = 'running'
                """,
                (error, now, now),
            )
            return int(cursor.rowcount or 0)

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def _row_to_dict(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "run_id": row[0],
        "thread_id": row[1],
        "user_id": row[2],
        "status": row[3],
        "created_at": row[4],
        "started_at": row[5],
        "finished_at": row[6],
        "model_name": row[7],
        "error": row[8],
        "total_tokens": row[9],
        "report_path": row[10],
    }


def runs_pg_dsn_from_env() -> str | None:
    """读取运行历史 PG DSN：优先 ENGRAM_RUNS_PG_DSN，再回退 checkpoint/PG DSN。"""
    for key in ("ENGRAM_RUNS_PG_DSN", "ENGRAM_CHECKPOINT_DSN", "ENGRAM_PG_DSN"):
        value = os.environ.get(key, "").strip()
        if value:
            return value
    return None


def default_sqlite_runs_path() -> str:
    """默认本地 SQLite 路径：复用 ENGRAM_GATEWAY_DB 或项目根 .engram/gateway.db。"""
    configured = os.environ.get("ENGRAM_GATEWAY_DB", "").strip()
    if configured == "memory":
        return ":memory:"
    if configured:
        return configured
    return str(_PROJECT_ROOT / ".engram" / "gateway.db")


def build_run_store(
    pg_dsn: str | None = None,
    sqlite_path: str | Path | None = None,
) -> RunStore:
    """构造 RunStore 实例：PG 优先且严格不静默降级；未配 PG 走本地 SqliteRunStore。"""
    effective_pg = (pg_dsn or runs_pg_dsn_from_env() or "").strip()
    if effective_pg:
        from engram.backend.agents.runtime.pg_run_store import PGRunStore

        # 显式配置了 PG DSN：连接失败直接抛错，绝不静默切回 SQLite
        return PGRunStore(effective_pg)
    target = sqlite_path if sqlite_path is not None else default_sqlite_runs_path()
    return SqliteRunStore(target)
