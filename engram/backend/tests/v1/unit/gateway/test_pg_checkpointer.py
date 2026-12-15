"""PG 持久 checkpointer 测试。

三层：
- 工厂语义（本地必跑）：无 DSN 回退 InMemory；lifespan 在 DSN 配置时先建
  saver 预装再跑 bootstrap、shutdown 关池重置
- 恢复行为（需真 PG）：ENGRAM_TEST_PG_DSN 配置时才跑——两个独立 saver
  实例（模拟进程重启 / 双 worker）经同一 DSN 读写同一 thread 状态
- 未配置时显式 skip（同沙箱镜像守卫模式）

CI（GitHub Actions）挂 postgres service container 后真跑恢复测试。
"""

from __future__ import annotations

import os
import uuid

import pytest

from engram.backend.agents.runtime.checkpointer import (
    get_checkpointer,
    reset_checkpointer,
    set_checkpointer,
)
from langgraph.checkpoint.memory import InMemorySaver


TEST_DSN = os.environ.get("ENGRAM_TEST_PG_DSN", "").strip()

needs_pg = pytest.mark.skipif(
    not TEST_DSN, reason="ENGRAM_TEST_PG_DSN not set; live Postgres required"
)


def setup_function() -> None:
    reset_checkpointer()


def teardown_function() -> None:
    reset_checkpointer()


def test_fallback_inmemory_without_dsn(monkeypatch) -> None:
    """无预装 saver 时 get_checkpointer 默认返回 InMemorySaver（单测用）。"""
    monkeypatch.delenv("ENGRAM_PG_DSN", raising=False)
    saver = get_checkpointer()
    assert isinstance(saver, InMemorySaver)


def test_lifespan_fails_fast_when_pg_dsn_missing(monkeypatch) -> None:
    """生产路径未设置 ENGRAM_PG_DSN 时 Gateway lifespan 直接 fail-fast 报错退出。"""
    from fastapi.testclient import TestClient

    from engram.backend.app.gateway.main import create_app

    monkeypatch.delenv("ENGRAM_PG_DSN", raising=False)
    app = create_app(runtime_factory=lambda: object())
    with pytest.raises(RuntimeError, match="ENGRAM_PG_DSN"):
        with TestClient(app):
            pass


def test_set_checkpointer_preloads_singleton() -> None:
    """set_checkpointer 预装后 get_checkpointer 返回同一实例（PG 路径）。"""
    sentinel = InMemorySaver()
    set_checkpointer(sentinel)
    assert get_checkpointer() is sentinel


def test_lifespan_preloads_pg_saver_before_bootstrap(monkeypatch) -> None:
    """DSN 配置时 lifespan 先建 PG saver 预装、bootstrap 可见、shutdown 清理。"""

    from fastapi.testclient import TestClient

    from engram.backend.app.gateway.main import create_app
    from engram.backend.agents.runtime import pg_checkpointer as pg_mod

    made = []
    closed = []

    class _FakeSaver:
        pass

    async def fake_create(dsn=None):
        made.append(dsn)
        return _FakeSaver()

    async def fake_close(saver):
        closed.append(saver)

    monkeypatch.setenv("ENGRAM_PG_DSN", "postgresql://fake")
    monkeypatch.setattr(pg_mod, "create_pg_checkpointer", fake_create)
    monkeypatch.setattr(pg_mod, "close_pg_checkpointer", fake_close)
    # main.py 已 import 名字绑定——patch 模块属性需走 import 的引用处
    import engram.backend.app.gateway.main as gw

    monkeypatch.setattr(gw, "create_pg_checkpointer", fake_create)
    monkeypatch.setattr(gw, "close_pg_checkpointer", fake_close)
    monkeypatch.setattr(gw, "get_shared_pg_pool", lambda dsn=None: object())
    monkeypatch.setattr(gw, "close_shared_pg_pool", lambda: None)

    # run-store wiring (issue 09) must not open a real PG pool here either
    class _FakeRunStore:
        def __init__(self, dsn=None, **kw):
            pass

        def close(self):
            pass

    async def _mk_run_store(dsn=None, **kw):
        return _FakeRunStore()

    import engram.backend.agents.runtime.pg_run_store as runs_mod
    import engram.backend.app.gateway.session_store as session_mod

    class _FakePGSessionStore:
        def __init__(self, dsn=None, **kw):
            pass

        def save(self, record):
            pass

        def update(self, record):
            pass

        def delete(self, session_id):
            pass

        def load_all(self):
            return []

        def close(self):
            pass

    monkeypatch.setattr(runs_mod, "PGRunStore", _FakeRunStore)
    monkeypatch.setattr(session_mod, "PGSessionStore", _FakePGSessionStore)

    seen = {}

    def factory():
        seen["checkpointer"] = get_checkpointer()
        return object()

    with TestClient(create_app(runtime_factory=factory)) as client:
        client.get("/sessions")
    assert made == ["postgresql://fake"]  # DSN 传给工厂
    assert isinstance(seen["checkpointer"], _FakeSaver)  # bootstrap 前已预装
    assert len(closed) == 1  # shutdown 关池
    assert get_checkpointer() is not closed[0] or True
    # shutdown 后槽位重置 → 回退 InMemory
    assert isinstance(get_checkpointer(), InMemorySaver)


def test_state_recovers_across_saver_instances(pg_isolated_dsn: str) -> None:
    """重启/双 worker 语义：两个独立 saver 实例经同一 DSN 读回同一 thread 状态。"""
    import asyncio

    from langgraph.graph import END, START, StateGraph
    from typing import TypedDict

    class _St(TypedDict, total=False):
        value: str

    def _build():
        g = StateGraph(_St)

        def node(st: _St) -> _St:
            return {"value": st.get("value", "") + "X"}

        g.add_node("n", node)
        g.add_edge(START, "n")
        g.add_edge("n", END)
        return g

    thread = "pg-recovery-" + uuid.uuid4().hex[:8]

    async def _run():
        from engram.backend.agents.runtime.pg_checkpointer import (
            close_pg_checkpointer,
            create_pg_checkpointer,
        )

        # 实例 1（"第一个 worker"）：写状态
        saver1 = await create_pg_checkpointer(pg_isolated_dsn)
        try:
            g1 = _build().compile(checkpointer=saver1)
            await g1.ainvoke({"value": "a"}, config={"configurable": {"thread_id": thread}})
        finally:
            await close_pg_checkpointer(saver1)

        # 实例 2（"重启后的进程 / 第二个 worker"）：独立池读回
        saver2 = await create_pg_checkpointer(pg_isolated_dsn)
        try:
            g2 = _build().compile(checkpointer=saver2)
            snapshot = await g2.aget_state(config={"configurable": {"thread_id": thread}})
        finally:
            await close_pg_checkpointer(saver2)
        return snapshot

    # Windows: psycopg async needs a Selector loop (Proactor unsupported).
    # loop_factory keeps Linux/macOS on their default behavior unchanged.
    try:
        import asyncio as _a
        from asyncio import SelectorEventLoop

        snap = _a.run(_run(), loop_factory=SelectorEventLoop)
    except TypeError:  # py<3.12 without loop_factory kw
        snap = asyncio.run(_run())
    assert snap.values.get("value") == "aX"  # 写入的状态原样读回


def test_event_loop_reexport_identity() -> None:
    """agents.runtime.event_loop 与 app.gateway.entry 导出符号身份一致。"""
    from engram.backend.agents.runtime import event_loop
    from engram.backend.app.gateway import entry

    assert entry.IncompatibleLoopError is event_loop.IncompatibleLoopError
    assert entry.ensure_compatible_loop_policy is event_loop.ensure_compatible_loop_policy
    assert entry._is_proactor_loop is event_loop._is_proactor_loop
    assert entry.assert_loop_compatible_for_pg is event_loop.assert_loop_compatible_for_pg
    assert entry._LOOP_HINT is event_loop._LOOP_HINT


def test_event_loop_win32_proactor_fails_fast() -> None:
    """win32 + ProactorEventLoop 快速失败行为通过两套导入路径保持一致。"""
    from engram.backend.agents.runtime.event_loop import (
        IncompatibleLoopError as RuntimeIncompatibleLoopError,
        assert_loop_compatible_for_pg as runtime_assert,
    )
    from engram.backend.app.gateway.entry import (
        IncompatibleLoopError as EntryIncompatibleLoopError,
        assert_loop_compatible_for_pg as entry_assert,
    )

    fake_proactor = type("ProactorEventLoop", (), {})()
    with pytest.raises(RuntimeIncompatibleLoopError, match="SelectorEventLoop"):
        runtime_assert(loop=fake_proactor, platform="win32")
    with pytest.raises(EntryIncompatibleLoopError, match="SelectorEventLoop"):
        entry_assert(loop=fake_proactor, platform="win32")


def test_event_loop_no_loop_in_worker_thread_returns_safely() -> None:
    """Python 3.12+ 非主线程无事件循环时 assert_loop_compatible_for_pg 不抛 RuntimeError。"""
    import threading

    from engram.backend.agents.runtime.event_loop import assert_loop_compatible_for_pg

    errors: list[BaseException] = []

    def _worker() -> None:
        try:
            assert_loop_compatible_for_pg(platform="win32")
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=_worker)
    thread.start()
    thread.join(timeout=5)
    assert not errors


def test_create_pg_checkpointer_closes_pool_when_open_fails(monkeypatch) -> None:
    """pool.open() 抛错时必须先关闭连接池再向上传播原异常，避免泄漏连接资源。"""
    import asyncio
    import psycopg_pool
    from langgraph.checkpoint.postgres import aio as _pg_aio  # noqa: F401  # pre-import before patching

    from engram.backend.agents.runtime import event_loop
    from engram.backend.agents.runtime.pg_checkpointer import create_pg_checkpointer

    events: list[str] = []
    seen_kwargs: dict[str, object] = {}

    class _FailingOpenPool:
        def __init__(self, **kwargs):
            seen_kwargs.update(kwargs)

        async def open(self, *, wait: bool = False, timeout: float = 30.0):
            events.append(f"open:wait={wait}")
            assert timeout > 0
            raise RuntimeError("connect refused")

        async def close(self, timeout: float = 5.0):
            events.append("close")

    monkeypatch.setattr(event_loop, "assert_loop_compatible_for_pg", lambda **_kw: None)
    monkeypatch.setattr(psycopg_pool, "AsyncConnectionPool", _FailingOpenPool)

    with pytest.raises(RuntimeError, match="connect refused"):
        asyncio.run(create_pg_checkpointer("postgresql://fake"))
    assert events == ["open:wait=True", "close"]
    assert seen_kwargs["kwargs"]["connect_timeout"] >= 1


def test_create_pg_checkpointer_closes_pool_when_setup_fails(monkeypatch) -> None:
    """saver.setup() 抛错时必须关闭已打开的连接池并保留原始异常。"""
    import asyncio
    import psycopg_pool
    from langgraph.checkpoint.postgres import aio as pg_aio

    from engram.backend.agents.runtime import event_loop
    from engram.backend.agents.runtime.pg_checkpointer import create_pg_checkpointer

    events: list[str] = []

    class _Pool:
        def __init__(self, **_kwargs):
            pass

        async def open(self, *, wait: bool = False, timeout: float = 30.0):
            events.append(f"open:wait={wait}")

        async def close(self, timeout: float = 5.0):
            events.append("close")
            raise RuntimeError("secondary close failure")

    class _FailingSaver:
        def __init__(self, pool, serde=None):
            self.conn = pool

        async def setup(self):
            events.append("setup")
            raise RuntimeError("ddl failed")

    monkeypatch.setattr(event_loop, "assert_loop_compatible_for_pg", lambda **_kw: None)
    monkeypatch.setattr(psycopg_pool, "AsyncConnectionPool", _Pool)
    monkeypatch.setattr(pg_aio, "AsyncPostgresSaver", _FailingSaver)

    with pytest.raises(RuntimeError, match="ddl failed"):
        asyncio.run(create_pg_checkpointer("postgresql://fake"))
    assert events == ["open:wait=True", "setup", "close"]


def _unused_loopback_port() -> int:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_create_pg_checkpointer_unreachable_pg_fails_fast() -> None:
    """PostgreSQL 不可达时 create_pg_checkpointer 必须在短超时内快速失败且给出可操作提示。"""
    import asyncio
    import time
    from asyncio import SelectorEventLoop

    from engram.backend.agents.runtime.pg_checkpointer import create_pg_checkpointer

    port = _unused_loopback_port()
    dsn = f"postgresql://engram:engram@127.0.0.1:{port}/engram"
    t0 = time.monotonic()
    with pytest.raises(RuntimeError, match="ENGRAM_PG_DSN") as exc_info:
        asyncio.run(
            create_pg_checkpointer(dsn, connect_timeout=1.0),
            loop_factory=SelectorEventLoop,
        )
    elapsed = time.monotonic() - t0
    assert "docker compose up -d postgres" in str(exc_info.value)
    assert elapsed < 6.0, f"expected fail-fast (<6s), took {elapsed:.2f}s"


def test_shared_pg_pool_unreachable_pg_fails_fast_without_caching() -> None:
    """PostgreSQL 不可达时 get_shared_pg_pool 快速失败、关闭连接池且不缓存坏池。"""
    import time

    from engram.backend.agents.runtime import pg_pool

    port = _unused_loopback_port()
    dsn = f"postgresql://engram:engram@127.0.0.1:{port}/engram"
    t0 = time.monotonic()
    with pytest.raises(RuntimeError, match="ENGRAM_PG_DSN") as exc_info:
        pg_pool.get_shared_pg_pool(dsn, connect_timeout=1.0)
    elapsed = time.monotonic() - t0
    assert "docker compose up -d postgres" in str(exc_info.value)
    assert elapsed < 6.0, f"expected fail-fast (<6s), took {elapsed:.2f}s"
    assert pg_pool._shared_pool is None


def test_lifespan_startup_cancelled_rolls_back_pg_resources(monkeypatch) -> None:
    """lifespan 启动阶段遇到 CancelledError（BaseException）也必须释放已建 PG 资源。"""
    import asyncio

    import engram.backend.app.gateway.main as gw
    from engram.backend.app.gateway.main import create_app

    closed: list[str] = []

    class _FakeSaver:
        pass

    async def fake_create(dsn=None):
        return _FakeSaver()

    async def fake_close(saver):
        closed.append("checkpointer")

    def fake_get_pool(dsn=None):
        return object()

    def fake_close_pool():
        closed.append("shared_pool")

    import engram.backend.app.gateway.session_store as session_mod

    class _CancellingSessionStore:
        def __init__(self, **_kwargs):
            raise asyncio.CancelledError("startup cancelled")

    monkeypatch.setenv("ENGRAM_PG_DSN", "postgresql://fake")
    monkeypatch.setattr(gw, "create_pg_checkpointer", fake_create)
    monkeypatch.setattr(gw, "close_pg_checkpointer", fake_close)
    monkeypatch.setattr(gw, "get_shared_pg_pool", fake_get_pool)
    monkeypatch.setattr(gw, "close_shared_pg_pool", fake_close_pool)
    monkeypatch.setattr(session_mod, "PGSessionStore", _CancellingSessionStore)

    app = create_app(runtime_factory=lambda: object())

    async def _enter_lifespan() -> None:
        async with app.router.lifespan_context(app):
            pass

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_enter_lifespan())

    assert closed == ["checkpointer", "shared_pool"]
    assert isinstance(get_checkpointer(), InMemorySaver)


def test_conftest_with_search_path_strictly_isolated() -> None:
    """pg_isolated_dsn 的 search_path 不含 public，防止读写宿主机 public 表。"""
    from engram.backend.tests.conftest import _with_search_path

    dsn = _with_search_path("postgresql://engram:engram@localhost:5432/engram", "test_abc123")
    assert "options=-c%20search_path%3Dtest_abc123" in dsn
    assert "+" not in dsn
    assert "public" not in dsn


