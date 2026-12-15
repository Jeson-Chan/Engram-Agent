"""测试根 conftest — 全局隔离 + PostgreSQL Schema 隔离夹具 + 网关内存替身。

1. .env 剥离：仓库根若存在真实 .env，gateway.main 导入期的 load_dotenv 会把它灌进
   测试进程。autouse fixture 剥离运行时键并在测试结束时关闭共享 PG 连接池。
2. ``pg_isolated_dsn`` / ``pg_pool``：当 ``ENGRAM_TEST_PG_DSN`` 未设置时自动 skip；
   已设置时为每个测试动态创建独立临时 Schema（``test_<hex>``）并在 teardown 级联销毁，
   实现毫秒级真 PostgreSQL 隔离。
3. ``in_memory_gateway_stores``：为不测 SQL 的网关 HTTP/SSE 路由单测提供显式
   ``InMemorySaver`` + ``InMemorySessionStore`` + ``InMemoryRunStore`` 注入。
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import pytest

from engram.backend.agents.runtime.pg_pool import close_shared_pg_pool

# gateway.main 的 load_dotenv 会从仓库根 .env 注入的运行时键（测试密封基线=全部缺席）
_DOTENV_RUNTIME_KEYS = (
    "ENGRAM_REDIS_URL",
    "ENGRAM_MEMORY_CONNECT_TIMEOUT",
    "ENGRAM_MEMORY_TTL_SECONDS",
    "ENGRAM_PG_DSN",
    "ENGRAM_MEMORY_USE",
    "ENGRAM_MEMORY_PHASE2_ENABLED",
    "ENGRAM_SKILL_ENABLED",
    "ENGRAM_SANDBOX_USE",
    "ENGRAM_SANDBOX_ALLOW_HOST_BASH",
    "ENGRAM_MCP_ENABLED",
    "ENGRAM_MULTIAGENT_ENABLED",
    "ENGRAM_WEB_UI_ENABLED",
    "ENGRAM_WEB_UI_DIST",
    "ENGRAM_SKILL_EVOLVE_ENABLED",
    "ENGRAM_SKILL_EVAL_ENABLED",
    "ENGRAM_SKILL_DIRS",
    "ENGRAM_SKILL_INCLUDE_BUILTIN",
    "ENGRAM_MCP_CONFIG_PATH",
    "ENGRAM_MEMORY_STORAGE_PATH",
    "ENGRAM_GATEWAY_URL",
    "ENGRAM_GATEWAY_ADMIN_TOKEN",
    "ENGRAM_GATEWAY_AUTH_TOKEN",
    "ENGRAM_MULTIAGENT_L2_ENABLED",
    "ENGRAM_MULTIAGENT_L3_ENABLED",
    "ENGRAM_LOCALE",
)


@pytest.fixture(autouse=True)
def _hermetic_runtime_env(monkeypatch):
    """每测试：剥离 .env 注入的运行时键，并在结束后清理共享 PG 连接池。"""
    for key in _DOTENV_RUNTIME_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr("engram.backend.app.i18n._current_locale", None)
    yield
    close_shared_pg_pool()


def _with_search_path(base_dsn: str, schema_name: str) -> str:
    parts = urlsplit(base_dsn)
    params = [
        (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k != "options"
    ]
    params.append(("options", f"-c search_path={schema_name}"))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(params, quote_via=quote), parts.fragment))


@pytest.fixture
def pg_isolated_dsn() -> Iterator[str]:
    """为单个测试动态创建独立临时 PostgreSQL Schema，结束后级联清理。"""
    base_dsn = os.environ.get("ENGRAM_TEST_PG_DSN", "").strip()
    if not base_dsn:
        pytest.skip("ENGRAM_TEST_PG_DSN not set")

    import psycopg

    schema_name = f"test_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(base_dsn, autocommit=True) as admin_conn:
        admin_conn.execute(f"CREATE SCHEMA {schema_name}")

    isolated_dsn = _with_search_path(base_dsn, schema_name)
    try:
        yield isolated_dsn
    finally:
        close_shared_pg_pool()
        with psycopg.connect(base_dsn, autocommit=True) as admin_conn:
            admin_conn.execute(f"DROP SCHEMA IF EXISTS {schema_name} CASCADE")


@pytest.fixture
def pg_pool(pg_isolated_dsn: str) -> Iterator[Any]:
    """基于 ``pg_isolated_dsn`` 的独立 ``ConnectionPool``。"""
    from psycopg_pool import ConnectionPool

    pool = ConnectionPool(conninfo=pg_isolated_dsn, min_size=1, max_size=4, open=True)
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture
def in_memory_gateway_stores() -> dict[str, Any]:
    """网关路由单测专用内存存储替身（可直接解包传入 ``create_app(**in_memory_gateway_stores)``）。"""
    from langgraph.checkpoint.memory import InMemorySaver

    from engram.backend.agents.runtime.run_store import InMemoryRunStore
    from engram.backend.app.gateway.session_store import InMemorySessionStore

    return {
        "checkpointer_override": InMemorySaver(),
        "session_store_override": InMemorySessionStore(),
        "run_store_override": InMemoryRunStore(),
    }
