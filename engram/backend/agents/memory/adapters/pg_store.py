"""PostgresMemoryStore - L3 cold-tier memory on Postgres (adapters, issue 07).

Cold tier = full sediment of all traces (no TTL - it is the fallback the
hot tier evicts into). Payload stored as JSONB using the same serializer
as RedisMemoryStore (_dump/_load), so both tiers speak one format.

Schema (created idempotently on connect):
    memory_traces(trace_id PK, user_id, thread_id, payload JSONB,
                  created_at FLOAT, updated_at)
user_id/thread_id lifted into columns for partition queries + migration
bookkeeping; created_at as a column feeds list_by_filter max_age checks
without parsing payloads.

Connection: sync psycopg + ConnectionPool (manager/worker call paths are
synchronous; the gateway already offloads them via asyncio.to_thread).
Pool opened eagerly on construction.
"""

from __future__ import annotations

import logging
import math
import os
import time
from collections.abc import Iterable
from typing import Any

from psycopg_pool import ConnectionPool

from engram.backend.agents.memory.exceptions import (
    MemoryConflictError,
    MemoryNotFoundError,
)
from engram.backend.agents.memory.adapters.redis_store import _dump, _load
from engram.backend.agents.memory.schema import MemoryTrace, MemoryType
from engram.backend.agents.memory.types import MemoryFilter

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_traces (
    trace_id  TEXT PRIMARY KEY,
    user_id   TEXT NOT NULL DEFAULT 'default',
    thread_id TEXT NOT NULL DEFAULT 'default',
    payload   JSONB NOT NULL,
    created_at FLOAT NOT NULL DEFAULT 0,
    updated_at FLOAT NOT NULL DEFAULT 0
)
"""

_EVICTION_OUTBOX_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_hot_eviction_outbox (
    trace_id   TEXT PRIMARY KEY,
    created_at FLOAT NOT NULL DEFAULT 0
)
"""


_DEFAULT_CONNECT_TIMEOUT = 3.0


def _resolve_connect_timeout(connect_timeout: float | None) -> float:
    if connect_timeout is not None:
        return max(0.05, float(connect_timeout))
    raw = os.environ.get("ENGRAM_MEMORY_CONNECT_TIMEOUT", "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return _DEFAULT_CONNECT_TIMEOUT


class PostgresMemoryStore:
    """Cold-tier memory store (MemoryStore Protocol) on Postgres."""

    def __init__(
        self,
        dsn: str | None = None,
        *,
        pool: ConnectionPool | None = None,
        min_size: int = 1,
        max_size: int = 5,
        connect_timeout: float | None = None,
    ) -> None:
        timeout = _resolve_connect_timeout(connect_timeout)
        if pool is not None:
            self._pool = pool
            self._owns_pool = False
        else:
            from engram.backend.agents.runtime.pg_pool import require_pg_dsn

            effective_dsn = require_pg_dsn(dsn)
            pg_connect_timeout = max(1, int(math.ceil(timeout)))
            self._pool = ConnectionPool(
                conninfo=effective_dsn,
                min_size=min_size,
                max_size=max_size,
                open=True,
                timeout=timeout,
                kwargs={"connect_timeout": pg_connect_timeout},
            )
            self._owns_pool = True
        try:
            with self._pool.connection(timeout=timeout) as conn:
                conn.execute(_SCHEMA)
                conn.execute(_EVICTION_OUTBOX_SCHEMA)
        except Exception:
            if self._owns_pool:
                try:
                    self._pool.close()
                except Exception:
                    logger.debug("Ignoring pool close error during PostgresMemoryStore init rollback", exc_info=True)
            raise
        logger.info("PostgresMemoryStore ready (dsn configured)")

    def close(self) -> None:
        if self._owns_pool:
            self._pool.close()

    # ---- protocol methods ----

    def add(self, trace: MemoryTrace) -> None:
        user_id, thread_id = self._partition_of(trace)
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM memory_traces WHERE trace_id = %s", (trace.id,)
            ).fetchone()
            if row is not None:
                raise MemoryConflictError(
                    "trace already exists: " + trace.id,
                    old_id=trace.id, new_id=trace.id,
                )
            conn.execute(
                "INSERT INTO memory_traces"
                " (trace_id, user_id, thread_id, payload, created_at, updated_at)"
                " VALUES (%s, %s, %s, %s, %s, %s)",
                (trace.id, user_id, thread_id, _dump(trace),
                 trace.created_at, time.time()),
            )

    def get(self, trace_id: str) -> MemoryTrace | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT payload FROM memory_traces WHERE trace_id = %s", (trace_id,)
            ).fetchone()
        if row is None:
            return None
        return _load(row[0])

    def update(self, trace: MemoryTrace) -> None:
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM memory_traces WHERE trace_id = %s", (trace.id,)
            ).fetchone()
            if row is None:
                raise MemoryNotFoundError(trace.id)
            conn.execute(
                "UPDATE memory_traces SET payload = %s, updated_at = %s"
                " WHERE trace_id = %s",
                (_dump(trace), time.time(), trace.id),
            )

    def batch_update(self, traces: list[MemoryTrace]) -> None:
        with self._pool.connection() as conn:
            for trace in traces:
                row = conn.execute(
                    "SELECT 1 FROM memory_traces WHERE trace_id = %s", (trace.id,)
                ).fetchone()
                if row is None:
                    raise MemoryNotFoundError(trace.id)
                conn.execute(
                    "UPDATE memory_traces SET payload = %s, updated_at = %s"
                    " WHERE trace_id = %s",
                    (_dump(trace), time.time(), trace.id),
                )

    def contains(self, trace_id: str) -> bool:
        """无副作用存在探测（主键索引查询，不反序列化 JSONB）。"""
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM memory_traces WHERE trace_id = %s", (trace_id,)
            ).fetchone()
        return row is not None

    def record_pending_hot_evictions(self, trace_ids: Iterable[str]) -> None:
        """持久化热层待驱逐 tombstone outbox（跨重启保证物理清理 Redis 残键）。"""
        ids = [str(tid) for tid in trace_ids if tid]
        if not ids:
            return
        now = time.time()
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO memory_hot_eviction_outbox (trace_id, created_at)"
                    " VALUES (%s, %s) ON CONFLICT (trace_id) DO NOTHING",
                    [(tid, now) for tid in ids],
                )

    def list_pending_hot_evictions(self) -> list[str]:
        """读取全部未完成的热层待驱逐 trace_id（启动重放用）。"""
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT trace_id FROM memory_hot_eviction_outbox"
            ).fetchall()
        return [row[0] for row in rows]

    def clear_pending_hot_evictions(self, trace_ids: Iterable[str]) -> None:
        """热层物理驱逐成功后清除对应 outbox 记录。"""
        ids = [str(tid) for tid in trace_ids if tid]
        if not ids:
            return
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    "DELETE FROM memory_hot_eviction_outbox WHERE trace_id = %s",
                    [(tid,) for tid in ids],
                )

    def remove(self, trace_id: str) -> None:
        with self._pool.connection() as conn:
            conn.execute("DELETE FROM memory_traces WHERE trace_id = %s", (trace_id,))
        # idempotent: deleting an absent row is a no-op

    def list_partition(
        self, user_id: str, thread_id: str | None = None
    ) -> list[str]:
        """分区定位（预览/删除共用同一谓词，design.md 决策 4）。

        返回该分区（user，或 user+thread）下的全部 trace_id，不产生副作用。
        """
        if thread_id is None:
            sql = "SELECT trace_id FROM memory_traces WHERE user_id = %s"
            params: tuple = (user_id,)
        else:
            sql = ("SELECT trace_id FROM memory_traces"
                   " WHERE user_id = %s AND thread_id = %s")
            params = (user_id, thread_id)
        with self._pool.connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [row[0] for row in rows]

    def remove_partition(
        self, user_id: str, thread_id: str | None = None
    ) -> list[str]:
        """按分区批量硬删除（design.md 决策 2）：单语句 RETURNING，天然原子。

        thread_id 为 None 时删除该 user 全部 thread 的记忆。
        返回实际删除的 trace_id 列表。
        """
        if thread_id is None:
            sql = ("DELETE FROM memory_traces WHERE user_id = %s"
                   " RETURNING trace_id")
            params: tuple = (user_id,)
        else:
            sql = ("DELETE FROM memory_traces WHERE user_id = %s"
                   " AND thread_id = %s RETURNING trace_id")
            params = (user_id, thread_id)
        with self._pool.connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        if rows:
            logger.info("removed %d traces from partition user=%s thread=%s",
                        len(rows), user_id, thread_id)
        return [row[0] for row in rows]

    def list_by_type(self, type: MemoryType) -> list[MemoryTrace]:
        return [t for t in self.list_all() if t.type == type]

    def list_by_filter(self, filter: MemoryFilter) -> list[MemoryTrace]:
        clauses: list[str] = []
        params: list[Any] = []
        if filter.type_filter is not None:
            clauses.append("payload->>'type' = %s")
            params.append(filter.type_filter.value)
        if filter.min_strength > 0.0:
            clauses.append("(payload->>'strength')::float >= %s")
            params.append(filter.min_strength)
        if filter.max_age_hours is not None:
            clauses.append("created_at >= %s")
            params.append(time.time() - filter.max_age_hours * 3600.0)
        if filter.metadata_filter:
            for key, value in filter.metadata_filter.items():
                clauses.append("payload->'metadata'->>%s = %s")
                params.extend([key, str(value)])
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT payload FROM memory_traces" + where, params
            ).fetchall()
        return [_load(row[0]) for row in rows]

    def list_all(self) -> list[MemoryTrace]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT payload FROM memory_traces ORDER BY created_at"
            ).fetchall()
        return [_load(row[0]) for row in rows]

    def count(self) -> int:
        with self._pool.connection() as conn:
            row = conn.execute("SELECT count(*) FROM memory_traces").fetchone()
            return int(row[0]) if row is not None else 0

    # ---- internals ----

    def _partition_of(self, trace: MemoryTrace) -> tuple[str, str]:
        # sentinel 对齐 "default-user"（与 RedisMemoryStore / 网关 _user_of 一致，
        # 否则跨层分区删除/查询定位不一致）
        user_id = str(trace.metadata.get("user_id", "default-user"))
        thread_id = trace.metadata.get("thread_id")
        if not thread_id:
            source = trace.source or ""
            if source.startswith("worker:"):
                thread_id = source.split(":")[1]
            else:
                thread_id = "default"
        return user_id, str(thread_id)
