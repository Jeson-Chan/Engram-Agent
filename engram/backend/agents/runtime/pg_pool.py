"""Unified PostgreSQL DSN resolution, shared ConnectionPool, and schema versioning.

Single source of truth for all PostgreSQL persistence layers across Engram:
- LangGraph checkpointer (`AsyncPostgresSaver`)
- Gateway `PGSessionStore` and `PGRunStore`
- Memory `PostgresMemoryStore`
- Skill `PGSkillStore`
- Multi-Agent metrics / evolution / eval stores

All components read the single environment variable ``ENGRAM_PG_DSN``.
"""

from __future__ import annotations

import logging
import math
import os
import threading
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from psycopg_pool import ConnectionPool

logger = logging.getLogger(__name__)

PG_DSN_ENV = "ENGRAM_PG_DSN"
_DEFAULT_CONNECT_TIMEOUT = 5.0
_POOL_CLOSE_TIMEOUT = 2.0

_SCHEMA_VERSIONS_DDL = """
CREATE TABLE IF NOT EXISTS engram_schema_versions (
    component  TEXT PRIMARY KEY,
    version    INTEGER NOT NULL,
    updated_at TEXT NOT NULL
)
"""

_pool_lock = threading.Lock()
_shared_pool: ConnectionPool | None = None
_shared_pool_dsn: str | None = None


def _has_connect_timeout(dsn: str) -> bool:
    """Return True if ``dsn`` already specifies a libpq ``connect_timeout`` parameter."""
    lower = dsn.lower()
    return "connect_timeout=" in lower


def _resolve_pool_timeouts(
    dsn: str,
    connect_timeout: float | None,
) -> tuple[float, dict[str, Any]]:
    """Compute bounded ``(open_timeout, conn_kwargs)`` for fail-fast PostgreSQL pools."""
    open_timeout = max(
        0.05,
        float(_DEFAULT_CONNECT_TIMEOUT if connect_timeout is None else connect_timeout),
    )
    conn_kwargs: dict[str, Any] = {}
    if not _has_connect_timeout(dsn):
        conn_kwargs["connect_timeout"] = max(1, int(math.ceil(open_timeout)))
    return open_timeout, conn_kwargs


def _close_pool_quietly(pool: Any) -> None:
    """Best-effort fast pool close (tolerates test doubles without a timeout kwarg)."""
    try:
        pool.close(timeout=_POOL_CLOSE_TIMEOUT)
    except TypeError:
        try:
            pool.close()
        except Exception:
            logger.debug("Ignoring error closing PG pool", exc_info=True)
    except Exception:
        logger.debug("Ignoring error closing PG pool", exc_info=True)


def _open_pool_or_fail_fast(pool: ConnectionPool, open_timeout: float) -> ConnectionPool:
    """Open ``pool`` waiting for an initial connection; close cleanly and fail fast on error."""
    import psycopg
    from psycopg_pool import PoolTimeout

    try:
        pool.open(wait=True, timeout=open_timeout)
    except BaseException as exc:
        _close_pool_quietly(pool)
        if isinstance(exc, (PoolTimeout, psycopg.OperationalError)):
            raise RuntimeError(
                f"Failed to connect to PostgreSQL ({PG_DSN_ENV}): {exc}. "
                "Start Postgres with `docker compose up -d postgres` or verify "
                f"{PG_DSN_ENV}."
            ) from exc
        raise
    return pool


def pg_dsn_from_env() -> str | None:
    """Return the configured ``ENGRAM_PG_DSN`` value, or ``None`` if unset/blank."""
    return os.environ.get(PG_DSN_ENV, "").strip() or None


def require_pg_dsn(dsn: str | None = None) -> str:
    """Resolve a non-empty PostgreSQL DSN or fail fast with actionable guidance."""
    effective = (dsn if dsn is not None else (pg_dsn_from_env() or "")).strip()
    if not effective:
        raise RuntimeError(
            f"PostgreSQL DSN is not configured (missing {PG_DSN_ENV}). "
            "Engram requires PostgreSQL for persistence. "
            "Run `engram init` to generate .env or start Postgres with "
            "`docker compose up -d postgres` and set "
            f"{PG_DSN_ENV}=postgresql://engram:engram@localhost:5432/engram."
        )
    return effective


def resolve_pg_pool(
    dsn: str | None = None,
    *,
    pool: ConnectionPool | None = None,
    min_size: int = 1,
    max_size: int = 5,
    connect_timeout: float | None = None,
) -> tuple[ConnectionPool, bool]:
    """Resolve ``(pool, owns_pool)`` for a store constructor.

    - Explicit ``pool`` provided -> reuse it (``owns_pool=False``).
    - Explicit ``dsn`` provided -> create a dedicated pool (``owns_pool=True``).
    - Neither provided -> reuse the process-wide shared pool from ``ENGRAM_PG_DSN``
      (``owns_pool=False``).
    """
    if pool is not None:
        return pool, False
    if dsn is not None:
        from psycopg_pool import ConnectionPool as _ConnectionPool

        effective = require_pg_dsn(dsn)
        open_timeout, conn_kwargs = _resolve_pool_timeouts(effective, connect_timeout)
        dedicated = _ConnectionPool(
            conninfo=effective,
            min_size=min_size,
            max_size=max_size,
            open=False,
            timeout=open_timeout,
            kwargs=conn_kwargs or None,
        )
        _open_pool_or_fail_fast(dedicated, open_timeout)
        return dedicated, True
    return get_shared_pg_pool(connect_timeout=connect_timeout), False


def get_shared_pg_pool(
    dsn: str | None = None,
    *,
    min_size: int = 1,
    max_size: int = 10,
    connect_timeout: float | None = None,
) -> ConnectionPool:
    """Return the process-wide shared synchronous ``ConnectionPool``."""
    global _shared_pool, _shared_pool_dsn
    effective = require_pg_dsn(dsn)
    with _pool_lock:
        if (
            _shared_pool is not None
            and not getattr(_shared_pool, "closed", False)
            and _shared_pool_dsn == effective
        ):
            return _shared_pool

        old_pool = _shared_pool
        _shared_pool = None
        _shared_pool_dsn = None
        if old_pool is not None and not getattr(old_pool, "closed", False):
            _close_pool_quietly(old_pool)

        from psycopg_pool import ConnectionPool as _ConnectionPool

        open_timeout, conn_kwargs = _resolve_pool_timeouts(effective, connect_timeout)
        new_pool = _ConnectionPool(
            conninfo=effective,
            min_size=min_size,
            max_size=max_size,
            open=False,
            timeout=open_timeout,
            kwargs=conn_kwargs or None,
        )
        _open_pool_or_fail_fast(new_pool, open_timeout)
        _shared_pool = new_pool
        _shared_pool_dsn = effective
        logger.info("Shared PostgreSQL ConnectionPool ready (max_size=%d)", max_size)
        return new_pool


def close_shared_pg_pool() -> None:
    """Close and reset the process-wide shared ``ConnectionPool`` if open."""
    global _shared_pool, _shared_pool_dsn
    with _pool_lock:
        pool = _shared_pool
        _shared_pool = None
        _shared_pool_dsn = None
    if pool is not None and not getattr(pool, "closed", False):
        _close_pool_quietly(pool)


def ensure_component_schema(
    conn: Any,
    component: str,
    target_version: int,
    ddl_statements: Sequence[str],
) -> int:
    """Idempotently execute DDL statements and record the component schema version.

    Runs inside a transaction on ``conn`` so DDL and version bookkeeping stay atomic.
    """
    now = datetime.now(timezone.utc).isoformat()
    with conn.transaction():
        conn.execute(_SCHEMA_VERSIONS_DDL)
        for raw_stmt in ddl_statements:
            stmt = raw_stmt.strip()
            if stmt:
                conn.execute(stmt)
        row = conn.execute(
            """
            INSERT INTO engram_schema_versions (component, version, updated_at)
            VALUES (%s, %s, %s)
            ON CONFLICT (component) DO UPDATE SET
                version = GREATEST(engram_schema_versions.version, EXCLUDED.version),
                updated_at = EXCLUDED.updated_at
            RETURNING version
            """,
            (component, int(target_version), now),
        ).fetchone()
    return int(row[0]) if row is not None else int(target_version)


def get_component_schema_version(conn: Any, component: str) -> int:
    """Return the recorded schema version for ``component`` (0 if absent)."""
    conn.execute(_SCHEMA_VERSIONS_DDL)
    row = conn.execute(
        "SELECT version FROM engram_schema_versions WHERE component = %s",
        (component,),
    ).fetchone()
    return int(row[0]) if row is not None else 0
