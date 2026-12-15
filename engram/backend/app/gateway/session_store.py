"""SessionStore — 会话映射持久层。

生产环境统一使用 ``PGSessionStore``（复用共享 PostgreSQL 连接池）；
``InMemorySessionStore`` 仅用于构造期占位与无数据库的网关单测显式注入。
"""

from __future__ import annotations

import json
import threading
from typing import TYPE_CHECKING, Any, Protocol

from engram.backend.agents.runtime.pg_pool import (
    ensure_component_schema,
    resolve_pg_pool,
)
from engram.backend.app.gateway.registry import SessionRecord

if TYPE_CHECKING:
    from psycopg_pool import ConnectionPool

_SCHEMA_VERSION = 1

_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS sessions (
        session_id TEXT PRIMARY KEY,
        thread_id  TEXT NOT NULL,
        user_id    TEXT NOT NULL,
        created_at TEXT NOT NULL,
        status     TEXT NOT NULL DEFAULT 'active',
        metadata   JSONB NOT NULL DEFAULT '{}'::jsonb
    )
    """,
)


class SessionStore(Protocol):
    """会话映射持久层协议（SessionRegistry 的后端）。"""

    def save(self, record: SessionRecord) -> None: ...

    def update(self, record: SessionRecord) -> None:
        """整记录覆盖写（重命名等）。"""
        ...

    def delete(self, session_id: str) -> None: ...

    def load_all(self) -> list[SessionRecord]: ...


class InMemorySessionStore:
    """内存实现（构造期占位 / 非数据库单测显式注入）。"""

    def __init__(self) -> None:
        self._records: dict[str, SessionRecord] = {}
        self._lock = threading.Lock()

    def save(self, record: SessionRecord) -> None:
        with self._lock:
            self._records[record.session_id] = record

    def update(self, record: SessionRecord) -> None:
        self.save(record)

    def delete(self, session_id: str) -> None:
        with self._lock:
            self._records.pop(session_id, None)

    def load_all(self) -> list[SessionRecord]:
        with self._lock:
            return sorted(
                self._records.values(),
                key=lambda r: r.created_at or "",
                reverse=True,
            )

    def close(self) -> None:
        return None


class PGSessionStore:
    """Postgres 会话映射持久层（支持复用共享 ``ConnectionPool`` 或独立 DSN）。"""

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
                ensure_component_schema(conn, "sessions", _SCHEMA_VERSION, _SCHEMA_STATEMENTS)
        except Exception:
            if self._owns_pool:
                self._pool.close()
            raise

    def save(self, record: SessionRecord) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO sessions
                    (session_id, thread_id, user_id, created_at, status, metadata)
                VALUES (%s, %s, %s, %s, %s, %s::jsonb)
                ON CONFLICT(session_id) DO UPDATE SET
                    thread_id = EXCLUDED.thread_id,
                    user_id = EXCLUDED.user_id,
                    created_at = EXCLUDED.created_at,
                    status = EXCLUDED.status,
                    metadata = EXCLUDED.metadata
                """,
                (
                    record.session_id,
                    record.thread_id,
                    record.user_id,
                    record.created_at,
                    record.status,
                    json.dumps(record.metadata, ensure_ascii=False),
                ),
            )

    def update(self, record: SessionRecord) -> None:
        self.save(record)

    def delete(self, session_id: str) -> None:
        with self._pool.connection() as conn:
            conn.execute("DELETE FROM sessions WHERE session_id = %s", (session_id,))

    def load_all(self) -> list[SessionRecord]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                """
                SELECT session_id, thread_id, user_id, created_at, status, metadata
                FROM sessions
                ORDER BY created_at DESC
                """
            ).fetchall()
        out: list[SessionRecord] = []
        for session_id, thread_id, user_id, created_at, status, metadata_val in rows:
            meta = metadata_val if isinstance(metadata_val, dict) else _loads(metadata_val)
            record = SessionRecord(
                session_id=session_id,
                thread_id=thread_id,
                user_id=user_id,
                created_at=created_at,
                metadata=meta,
            )
            record.status = status
            out.append(record)
        return out

    def close(self) -> None:
        if self._owns_pool:
            self._pool.close()


def _loads(raw: Any) -> dict[str, Any]:
    try:
        data = json.loads(raw or "{}")
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        return {}
