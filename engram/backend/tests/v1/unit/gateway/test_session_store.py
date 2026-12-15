"""SessionStore 持久化测试 — PGSessionStore + InMemorySessionStore + SessionRegistry。

验证：
- PGSessionStore save/load_all/delete/upsert/ordering 往返（含 metadata JSONB，依赖 pg_pool）
- SessionRegistry(store) 构造时回灌：重启语义（两个 Registry 实例共享同一 PG Schema）
- InMemorySessionStore 往返与排序（无 DB 必跑）
- store=None 保持纯内存旧行为
- 网关级重启：两个 create_app 共享同一 pg_isolated_dsn，重启后恢复会话
"""

from __future__ import annotations

import asyncio

import httpx

from engram.backend.app.gateway.registry import SessionRegistry
from engram.backend.app.gateway.session_store import (
    InMemorySessionStore,
    PGSessionStore,
)


def _make_record(**overrides):
    from engram.backend.app.gateway.registry import SessionRecord

    base = dict(
        session_id="sess-1", thread_id="thread-1", user_id="alice",
        created_at="2026-11-16T10:00:00+08:00", metadata={"topic": "记忆研究"},
    )
    base.update(overrides)
    return SessionRecord(**base)


class TestPGSessionStore:
    def test_save_load_roundtrip(self, pg_pool):
        store = PGSessionStore(pool=pg_pool)
        record = _make_record(metadata={"topic": "记忆研究", "nested": {"a": 1}})
        store.save(record)

        loaded = store.load_all()
        assert len(loaded) == 1
        got = loaded[0]
        assert got.session_id == "sess-1"
        assert got.thread_id == "thread-1"
        assert got.user_id == "alice"
        assert got.metadata == {"topic": "记忆研究", "nested": {"a": 1}}

    def test_delete_removes(self, pg_pool):
        store = PGSessionStore(pool=pg_pool)
        store.save(_make_record())
        store.delete("sess-1")
        assert store.load_all() == []

    def test_upsert_on_conflict(self, pg_pool):
        store = PGSessionStore(pool=pg_pool)
        store.save(_make_record(user_id="alice"))
        store.save(_make_record(user_id="bob"))
        loaded = store.load_all()
        assert len(loaded) == 1
        assert loaded[0].user_id == "bob"

    def test_load_all_orders_newest_first(self, pg_pool):
        store = PGSessionStore(pool=pg_pool)
        store.save(_make_record(session_id="s-old", created_at="2026-11-16T09:00:00+08:00"))
        store.save(_make_record(session_id="s-new", created_at="2026-11-16T11:00:00+08:00"))
        store.save(_make_record(session_id="s-mid", created_at="2026-11-16T10:00:00+08:00"))
        assert [r.session_id for r in store.load_all()] == ["s-new", "s-mid", "s-old"]


class TestRegistryPersistence:
    def test_registry_reload_sees_prior_sessions(self, pg_pool):
        """重启语义：第二个 Registry（同 PG Schema）回灌第一个的会话。"""
        first = SessionRegistry(store=PGSessionStore(pool=pg_pool))
        record = first.create(user_id="alice", metadata={"topic": "demo"})

        second = SessionRegistry(store=PGSessionStore(pool=pg_pool))
        assert second.get(record.session_id) is not None
        assert second.get(record.session_id).thread_id == record.thread_id
        assert len(second.list()) == 1

    def test_registry_delete_persists(self, pg_pool):
        first = SessionRegistry(store=PGSessionStore(pool=pg_pool))
        record = first.create()
        first.delete(record.session_id)

        second = SessionRegistry(store=PGSessionStore(pool=pg_pool))
        assert second.get(record.session_id) is None
        assert second.list() == []

    def test_registry_without_store_keeps_legacy(self):
        registry = SessionRegistry()
        record = registry.create()
        assert registry.get(record.session_id) is record
        assert registry.delete(record.session_id) is True

    def test_registry_list_orders_newest_first(self):
        store = InMemorySessionStore()
        store.save(_make_record(session_id="s-old", created_at="2026-11-16T09:00:00+08:00"))
        store.save(_make_record(session_id="s-new", created_at="2026-11-16T11:00:00+08:00"))
        store.save(_make_record(session_id="s-mid", created_at="2026-11-16T10:00:00+08:00"))
        registry = SessionRegistry(store=store)
        assert [r.session_id for r in registry.list()] == ["s-new", "s-mid", "s-old"]


class TestInMemoryStore:
    def test_roundtrip(self):
        store = InMemorySessionStore()
        store.save(_make_record())
        assert [r.session_id for r in store.load_all()] == ["sess-1"]
        store.delete("sess-1")
        assert store.load_all() == []

    def test_load_all_orders_newest_first(self):
        store = InMemorySessionStore()
        store.save(_make_record(session_id="s-old", created_at="2026-11-16T09:00:00+08:00"))
        store.save(_make_record(session_id="s-new", created_at="2026-11-16T11:00:00+08:00"))
        store.save(_make_record(session_id="s-mid", created_at="2026-11-16T10:00:00+08:00"))
        assert [r.session_id for r in store.load_all()] == ["s-new", "s-mid", "s-old"]


class TestGatewayRestart:
    """网关级重启：两个 create_app 共享同一 PostgreSQL Schema。"""

    def test_sessions_survive_gateway_restart(self, pg_isolated_dsn, monkeypatch):
        from engram.backend.app.gateway.entry import ensure_compatible_loop_policy
        from engram.backend.app.gateway.main import create_app

        ensure_compatible_loop_policy()
        monkeypatch.setenv("ENGRAM_PG_DSN", pg_isolated_dsn)

        async def _scenario() -> None:
            app1 = create_app(runtime_factory=lambda: object())
            async with app1.router.lifespan_context(app1):
                transport1 = httpx.ASGITransport(app=app1)
                async with httpx.AsyncClient(transport=transport1, base_url="http://testserver") as c1:
                    created = (
                        await c1.post("/sessions", json={"user_id": "alice", "metadata": {"topic": "demo"}})
                    ).json()
                    assert (await c1.get(f"/sessions/{created['session_id']}")).status_code == 200

            app2 = create_app(runtime_factory=lambda: object())
            async with app2.router.lifespan_context(app2):
                transport2 = httpx.ASGITransport(app=app2)
                async with httpx.AsyncClient(transport=transport2, base_url="http://testserver") as c2:
                    listed = (await c2.get("/sessions")).json()
                    assert any(s["session_id"] == created["session_id"] for s in listed)
                    detail = (await c2.get(f"/sessions/{created['session_id']}")).json()
                    assert detail["thread_id"] == created["thread_id"]
                    assert detail["user_id"] == "alice"
                    assert (await c2.delete(f"/sessions/{created['session_id']}")).status_code == 204
                    assert (await c2.get(f"/sessions/{created['session_id']}")).status_code == 404
                    assert (await c2.get("/sessions")).json() == []

        try:
            from asyncio import SelectorEventLoop

            asyncio.run(_scenario(), loop_factory=SelectorEventLoop)
        except TypeError:
            asyncio.run(_scenario())
