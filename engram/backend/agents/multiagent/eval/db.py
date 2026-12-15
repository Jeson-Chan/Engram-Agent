"""L3 PostgreSQL schema management — 2 decision log tables + component version v3."""
from __future__ import annotations

from typing import TYPE_CHECKING

from engram.backend.agents.multiagent.evolution.db import (
    MULTIAGENT_SCHEMA_STATEMENTS,
    ensure_multiagent_schema,
)
from engram.backend.agents.runtime.pg_pool import resolve_pg_pool

if TYPE_CHECKING:
    from psycopg_pool import ConnectionPool

_L3_SCHEMA_VERSION = 3


class L3SchemaManager:
    """L3 PostgreSQL schema manager (decision log + archive tables, idempotent)."""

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
                ensure_multiagent_schema(conn, _L3_SCHEMA_VERSION)
        except Exception:
            if self._owns_pool:
                self._pool.close()
            raise

    @property
    def schema_version(self) -> int:
        return _L3_SCHEMA_VERSION

    def close(self) -> None:
        if self._owns_pool:
            self._pool.close()


__all__ = ["L3SchemaManager", "MULTIAGENT_SCHEMA_STATEMENTS", "_L3_SCHEMA_VERSION"]
