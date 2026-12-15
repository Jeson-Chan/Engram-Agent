"""记忆查询端点测试 — gateway-client-api / 记忆查询。

验证（spec 场景）：
- 搜索记忆：关键词 + 类型过滤，返回匹配记忆及热/冷层标记
- 记忆统计：hot / cold / forgotten / consolidation 数量
- 用户过滤：Alice 的记忆不出现在 Bob 的查询（跨用户隔离）
- 503：记忆未配置（memory_provider 缺席）
- 层过滤 / 遗忘过滤 / 强度过滤 / limit

用 fakeredis 热层 + fake 冷层组成真实 TieredMemoryStore（layer 语义真实）。
"""

from __future__ import annotations

import fakeredis
from fastapi.testclient import TestClient

from engram.backend.agents.memory.adapters.redis_store import RedisMemoryStore
from engram.backend.agents.memory.adapters.tiered_store import TieredMemoryStore
from engram.backend.agents.memory.schema import MemoryTrace, MemoryType
from engram.backend.app.gateway.main import create_app


class _FakeCold:
    """冷层 stub：固定列表（MemoryStore 协议子集）。"""

    def __init__(self, traces: list[MemoryTrace]) -> None:
        self._traces = {t.id: t for t in traces}

    def add(self, trace) -> None:
        self._traces[trace.id] = trace

    def get(self, trace_id: str):
        return self._traces.get(trace_id)

    def update(self, trace) -> None:
        self._traces[trace.id] = trace

    def remove(self, trace_id: str) -> None:
        self._traces.pop(trace_id, None)

    def list_all(self) -> list:
        return list(self._traces.values())


def _trace(trace_id: str, content: str, *, user_id: str | None = None,
           type_: MemoryType = MemoryType.EPISODIC,
           strength: float = 0.8, metadata: dict | None = None) -> MemoryTrace:
    md = dict(metadata or {})
    if user_id is not None:
        md["user_id"] = user_id
    return MemoryTrace(
        id=trace_id, content=content, type=type_, strength=strength,
        created_at=1_700_000_000.0, source="worker:t1", metadata=md,
    )


def _build_store():
    hot = RedisMemoryStore(fakeredis.FakeStrictRedis(decode_responses=True))
    cold = _FakeCold([])
    return TieredMemoryStore(hot, cold)


def _make_runtime(store):
    provider = SimpleProvider(store)

    class _Runtime:
        capability_registry = SimpleNamespace(memory_provider=provider)
        run_manager = SimpleNamespace()
        researcher_model_name = "fake"

    return _Runtime()


class SimpleNamespace:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class SimpleProvider:
    def __init__(self, store, manager=None, retriever=None) -> None:
        self._store = store
        self._manager = manager
        self._retriever = retriever

    def store(self):
        return self._store

    def manager(self):
        return self._manager

    def retriever(self):
        return self._retriever


class _JournalingManager:
    """manager 桩：记录 _emit_journal 事件（memory.remove.* 留痕验证）。"""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def _emit_journal(self, event: str, payload: dict) -> None:
        self.events.append((event, payload))


def _client(runtime):
    from langgraph.checkpoint.memory import InMemorySaver

    from engram.backend.agents.runtime.run_store import InMemoryRunStore
    from engram.backend.app.gateway.session_store import InMemorySessionStore

    app = create_app(
        runtime_factory=lambda: runtime,
        checkpointer_override=InMemorySaver(),
        session_store_override=InMemorySessionStore(),
        run_store_override=InMemoryRunStore(),
    )
    return TestClient(app), app


def test_search_memory_with_type_and_layers():
    store = _build_store()
    # alice 的两条：一条仅冷层，一条双写（热）
    store._cold.add(_trace("t-cold", "alice cold only memory", user_id="alice"))
    store.add(_trace("t-hot", "alice semantic memory", user_id="alice",
                     type_=MemoryType.SEMANTIC))
    store._cold.add(_trace("t-bob", "bob private memory", user_id="bob"))

    client, _ = _client(_make_runtime(store))
    with client as c:
        resp = c.get("/memory/traces", params={"user_id": "alice", "q": "memory"})
    body = resp.json()
    assert resp.status_code == 200
    ids = {m["id"] for m in body}
    assert "t-bob" not in ids  # 跨用户隔离
    assert {"t-cold", "t-hot"} <= ids
    by_id = {m["id"]: m for m in body}
    assert by_id["t-hot"]["layer"] == "hot"
    assert by_id["t-cold"]["layer"] == "cold"
    assert by_id["t-hot"]["type"] == "semantic"

    # 类型过滤
    with client as c:
        semantic = c.get("/memory/traces", params={
            "user_id": "alice", "type": "semantic",
        }).json()
    assert {m["id"] for m in semantic} == {"t-hot"}


def test_memory_stats_counts():
    store = _build_store()
    store._cold.add(_trace("s1", "hot one", user_id="alice"))  # 仅冷
    store.add(_trace("s2", "hot two", user_id="alice"))  # 双写 → hot
    store._cold.add(_trace("s3", "forgotten one", user_id="alice",
                           metadata={"forgotten": True}))
    store._cold.add(_trace("s4", "consolidated knowledge", user_id="alice",
                           metadata={"consolidated_from": ["s1", "s2"]}))

    client, _ = _client(_make_runtime(store))
    with client as c:
        stats = c.get("/memory/stats", params={"user_id": "alice"}).json()

    assert stats["total"] == 4
    assert stats["hot"] == 1  # s2 双写
    assert stats["cold"] == 3  # s1/s3/s4 仅冷
    assert stats["forgotten"] == 1
    assert stats["consolidation"] == 1
    assert stats["tiered"] is True


def test_memory_stats_single_tier_flag_false():
    store = _FakeCold([_trace("m1", "single tier item", user_id="alice")])
    client, _ = _client(_make_runtime(store))
    with client as c:
        stats = c.get("/memory/stats", params={"user_id": "alice"}).json()
    assert stats["total"] == 1
    assert stats["tiered"] is False


def test_strength_and_forgotten_filters():
    store = _build_store()
    store._cold.add(_trace("w1", "weak memory alpha", user_id="alice", strength=0.2))
    store._cold.add(_trace("w2", "strong memory beta", user_id="alice", strength=0.9))
    store._cold.add(_trace("w3", "gone memory gamma", user_id="alice",
                           strength=0.9, metadata={"forgotten": True}))

    client, _ = _client(_make_runtime(store))
    with client as c:
        strong = c.get("/memory/traces", params={"user_id": "alice", "min_strength": 0.5}).json()
        forgotten = c.get("/memory/traces", params={"user_id": "alice", "forgotten": True}).json()
        alive = c.get("/memory/traces", params={"user_id": "alice", "forgotten": False}).json()

    assert {m["id"] for m in strong} == {"w2", "w3"}
    assert {m["id"] for m in forgotten} == {"w3"}
    assert {m["id"] for m in alive} == {"w1", "w2"}
    assert forgotten[0]["forgotten"] is True


def test_layer_filter_and_limit():
    store = _build_store()
    for i in range(5):
        store._cold.add(_trace(f"l{i}", f"cold item {i}", user_id="alice"))
    store.add(_trace("lh", "hot item", user_id="alice"))

    client, _ = _client(_make_runtime(store))
    with client as c:
        hot_only = c.get("/memory/traces", params={"layer": "hot"}).json()
        limited = c.get("/memory/traces", params={"limit": 2}).json()

    assert {m["id"] for m in hot_only} == {"lh"}
    assert len(limited) == 2


def test_memory_not_configured_503():
    class _Runtime:
        capability_registry = SimpleNamespace(memory_provider=None)
        run_manager = SimpleNamespace()
        researcher_model_name = "fake"

    client, _ = _client(_Runtime())
    with client as c:
        assert c.get("/memory/stats").status_code == 503
        assert c.get("/memory/traces").status_code == 503
        detail = c.get("/memory/stats").json()["detail"]
        assert "ENGRAM_MEMORY_USE" in detail


# ── DELETE /memory/traces（memory-management-ui 任务 2.1-2.4） ──

def test_delete_single_trace_and_404():
    store = _build_store()
    store.add(_trace("d1", "to be deleted", user_id="alice"))
    store._cold.add(_trace("d2", "stays", user_id="alice"))

    client, _ = _client(_make_runtime(store))
    with client as c:
        resp = c.delete("/memory/traces", params={"trace_id": "d1"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["grain"] == "trace" and body["deleted"] == 1

    with client as c:
        remaining = c.get("/memory/traces", params={"user_id": "alice"}).json()
        stats = c.get("/memory/stats", params={"user_id": "alice"}).json()
        gone = c.delete("/memory/traces", params={"trace_id": "d1"})
    assert {m["id"] for m in remaining} == {"d2"}
    assert stats["total"] == 1
    # 不存在的 trace id → 404
    assert gone.status_code == 404


def test_delete_single_preview_no_side_effect():
    store = _build_store()
    store.add(_trace("p1", "preview me", user_id="alice"))

    client, _ = _client(_make_runtime(store))
    with client as c:
        preview = c.delete("/memory/traces",
                           params={"trace_id": "p1", "preview": "true"}).json()
        stats = c.get("/memory/stats", params={"user_id": "alice"}).json()
        deleted = c.delete("/memory/traces", params={"trace_id": "p1"})
    assert preview["count"] == 1 and preview["preview"] is True
    assert stats["total"] == 1  # 预览无副作用
    assert deleted.status_code == 200


def test_delete_partition_thread_granularity():
    store = _build_store()
    store.add(_trace("a1", "alice t1", user_id="alice", metadata={"thread_id": "t1"}))
    store.add(_trace("a2", "alice t2", user_id="alice", metadata={"thread_id": "t2"}))
    store.add(_trace("b1", "bob t1", user_id="bob", metadata={"thread_id": "t1"}))

    client, _ = _client(_make_runtime(store))
    with client as c:
        preview = c.delete("/memory/traces", params={
            "user_id": "alice", "thread_id": "t1", "preview": "true",
        }).json()
        stats_before = c.get("/memory/stats").json()
        resp = c.delete("/memory/traces",
                        params={"user_id": "alice", "thread_id": "t1"})
        stats_after = c.get("/memory/stats").json()

    assert preview["grain"] == "thread"
    assert preview["count"] == 1 and preview["trace_ids"] == ["a1"]
    assert "scope_note" in preview and "首次" in preview["scope_note"]
    assert resp.status_code == 200
    body = resp.json()
    # 预览数量 == 实际删除数量（任务 2.4）
    assert body["deleted"] == preview["count"] == 1
    assert "scope_note" in body and "首次" in body["scope_note"]
    assert stats_after["total"] == stats_before["total"] - 1
    with client as c:
        alive = {m["id"] for m in c.get("/memory/traces").json()}
    assert alive == {"a2", "b1"}  # 相邻 thread/user 完好


def test_delete_partition_user_granularity():
    store = _build_store()
    store.add(_trace("a1", "alice t1", user_id="alice", metadata={"thread_id": "t1"}))
    store.add(_trace("a2", "alice t2", user_id="alice", metadata={"thread_id": "t2"}))
    store.add(_trace("b1", "bob t1", user_id="bob", metadata={"thread_id": "t1"}))

    client, _ = _client(_make_runtime(store))
    with client as c:
        preview = c.delete("/memory/traces",
                           params={"user_id": "alice", "preview": "true"}).json()
        resp = c.delete("/memory/traces", params={"user_id": "alice"})
        alive = {m["id"] for m in c.get("/memory/traces").json()}

    assert preview["grain"] == "user" and preview["count"] == 2
    assert "scope_note" not in preview
    assert resp.json()["deleted"] == 2
    assert "scope_note" not in resp.json()
    assert alive == {"b1"}


def test_delete_requires_granularity_and_rejects_mixed():
    store = _build_store()
    client, _ = _client(_make_runtime(store))
    with client as c:
        no_grain = c.delete("/memory/traces")
        mixed = c.delete("/memory/traces",
                         params={"trace_id": "x", "user_id": "alice"})
        thread_no_user = c.delete("/memory/traces", params={"thread_id": "t1"})
    assert no_grain.status_code == 400
    assert mixed.status_code == 400
    assert thread_no_user.status_code == 400


def test_delete_503_when_not_configured():
    class _Runtime:
        capability_registry = SimpleNamespace(memory_provider=None)
        run_manager = SimpleNamespace()
        researcher_model_name = "fake"

    client, _ = _client(_Runtime())
    with client as c:
        assert c.delete("/memory/traces", params={"trace_id": "x"}).status_code == 503
        assert c.delete("/memory/traces", params={"user_id": "alice"}).status_code == 503


def test_delete_emits_journal_events_without_content():
    store = _build_store()
    store.add(_trace("j1", "secret content abc", user_id="alice",
                     metadata={"thread_id": "t1"}))
    store.add(_trace("j2", "another secret def", user_id="alice",
                     metadata={"thread_id": "t1"}))
    manager = _JournalingManager()
    provider = SimpleProvider(store, manager=manager)

    class _Runtime:
        capability_registry = SimpleNamespace(memory_provider=provider)
        run_manager = SimpleNamespace()
        researcher_model_name = "fake"

    runtime = _Runtime()

    client, _ = _client(runtime)
    with client as c:
        c.delete("/memory/traces", params={"trace_id": "j1"})
        c.delete("/memory/traces",
                 params={"user_id": "alice", "thread_id": "t1"})

    events = dict(manager.events)
    assert "memory.remove.trace" in events
    assert "memory.remove.partition" in events
    part_event = events["memory.remove.partition"]
    assert part_event["grain"] == "thread" and part_event["user_id"] == "alice"
    assert part_event["thread_id"] == "t1" and part_event["deleted"] == 1
    # journal 不含记忆正文
    for _evt, payload in manager.events:
        assert "secret content" not in str(payload)


def test_delete_single_trace_returns_503_when_backend_raises_on_exists():
    """后端在 _exists 检查时故障（如 PG 断连）必须返回 503，而非误报 404。"""

    class _BrokenStore:
        def contains(self, trace_id: str) -> bool:
            raise ConnectionError("pg unavailable")

        def get(self, trace_id: str):
            raise ConnectionError("pg unavailable")

        def list_partition(self, user_id: str, thread_id: str | None = None):
            raise ConnectionError("pg unavailable")

        def remove(self, trace_id: str) -> None:
            raise ConnectionError("pg unavailable")

    client, _ = _client(_make_runtime(_BrokenStore()))
    with client as c:
        resp = c.delete("/memory/traces", params={"trace_id": "any-id"})
        preview_resp = c.delete(
            "/memory/traces", params={"trace_id": "any-id", "preview": "true"}
        )
        part_preview = c.delete(
            "/memory/traces", params={"user_id": "alice", "thread_id": "t1", "preview": "true"}
        )
        part_del = c.delete(
            "/memory/traces", params={"user_id": "alice", "thread_id": "t1"}
        )
    assert resp.status_code == 503
    assert preview_resp.status_code == 503
    assert part_preview.status_code == 503
    assert part_del.status_code == 503


def test_memory_stats_and_traces_return_503_when_backend_raises():
    """冷层故障时 GET /memory/stats 与 GET /memory/traces 必须返回 503，绝不假报空列表或零计数。"""

    class _ExplodingQueryStore:
        def iter_views(self):
            raise ConnectionError("pg unavailable")

        def list_all(self):
            raise ConnectionError("pg unavailable")

    client, _ = _client(_make_runtime(_ExplodingQueryStore()))
    with client as c:
        stats_resp = c.get("/memory/stats", params={"user_id": "alice"})
        traces_resp = c.get("/memory/traces", params={"user_id": "alice"})
    assert stats_resp.status_code == 503
    assert traces_resp.status_code == 503


def test_memory_status_lifecycle_stats_and_filter():
    from engram.backend.app.gateway.views import derive_memory_status

    store = _build_store()
    t_active = _trace("st-active", "fresh episodic fact", user_id="alice", strength=0.82)
    t_fading = _trace("st-fading", "old weak fact", user_id="alice", strength=0.20)
    t_cons = _trace(
        "st-cons",
        "consolidated rule",
        user_id="alice",
        type_=MemoryType.SEMANTIC,
        strength=0.75,
        metadata={"consolidated_from": ["st-active"]},
    )
    t_forg = _trace(
        "st-forg",
        "forgotten note",
        user_id="alice",
        strength=0.10,
        metadata={"forgotten": True},
    )
    for t in (t_active, t_fading, t_cons, t_forg):
        store.add(t)

    assert derive_memory_status(t_active) == "active"
    assert derive_memory_status(t_fading) == "fading"
    assert derive_memory_status(t_cons) == "consolidated"
    assert derive_memory_status(t_forg) == "forgotten"

    client, _ = _client(_make_runtime(store))
    with client as c:
        stats = c.get("/memory/stats", params={"user_id": "alice"}).json()
        fading_rows = c.get("/memory/traces", params={"user_id": "alice", "status": "fading"}).json()
        cons_rows = c.get("/memory/traces", params={"user_id": "alice", "status": "consolidated"}).json()
        all_rows = c.get("/memory/traces", params={"user_id": "alice"}).json()

    assert stats["active"] == 1
    assert stats["fading"] == 1
    assert stats["consolidation"] == 1
    assert stats["forgotten"] == 1
    assert stats["by_type"]["episodic"] == 3
    assert stats["by_type"]["semantic"] == 1
    assert [r["id"] for r in fading_rows] == ["st-fading"]
    assert [r["id"] for r in cons_rows] == ["st-cons"]
    by_id = {r["id"]: r for r in all_rows}
    assert by_id["st-cons"]["status"] == "consolidated"
    assert by_id["st-cons"]["consolidated"] is True
    assert by_id["st-cons"]["consolidated_from_count"] == 1


def test_recall_endpoint_cjk_and_readonly():
    from engram.backend.agents.memory.strategies.default.decay import EbbinghausDecayPolicy
    from engram.backend.agents.memory.strategies.default.retriever import HybridRetriever

    store = _build_store()
    store.add(_trace("zh-1", "用户偏好深色工业风界面", user_id="alice", strength=0.8))
    store.add(_trace("zh-2", "今天天气晴朗适合散步", user_id="alice", strength=0.9))
    retriever = HybridRetriever(store, EbbinghausDecayPolicy())

    runtime = SimpleNamespace(
        capability_registry=SimpleNamespace(
            memory_provider=SimpleProvider(store, retriever=retriever)
        ),
        run_manager=SimpleNamespace(),
        researcher_model_name="fake",
    )
    client, _ = _client(runtime)
    with client as c:
        resp = c.get("/memory/recall", params={"q": "深色界面", "user_id": "alice", "top_k": 5})
    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] >= 1
    assert body["items"][0]["id"] == "zh-1"
    assert body["items"][0]["access_count"] == 0
    assert store.get("zh-1").access_count == 0


def test_is_ui_visible_message_filters_internal_human_messages():
    from langchain_core.messages import AIMessage, HumanMessage
    from engram.backend.app.gateway.views import is_ui_visible_message

    assert is_ui_visible_message(HumanMessage(content="hello")) is True
    assert is_ui_visible_message(AIMessage(content="world")) is True
    assert is_ui_visible_message(HumanMessage(content="<recalled>", name="memory_recall")) is False
    assert (
        is_ui_visible_message(
            HumanMessage(content="hidden", additional_kwargs={"hide_from_ui": True})
        )
        is False
    )

