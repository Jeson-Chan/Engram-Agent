"""网关层会话 CRUD 外部行为测试 — HTTP 语义，不测内部实现。

- 生命周期：bootstrap 工厂 startup 只调一次，多请求不再触发
- 隔离：每会话独立 thread_id
- 只读 CRUD：列表（含 user_id 过滤）/ 详情 / 重命名 / 删除的 200/204/404
  （会话经 SessionRegistry 直接创建——POST /sessions 已随 web 前端移除）
- Swagger：/docs 可访问（面试现场即兴演示的入口）
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from engram.backend.app.gateway.main import create_app


def _client_with_counting_factory(calls: list) -> TestClient:
    """App + 计数 stub 工厂（lifespan 调一次 bootstrap_runtime 的替身）。"""
    from langgraph.checkpoint.memory import InMemorySaver

    from engram.backend.agents.runtime.run_store import InMemoryRunStore
    from engram.backend.app.gateway.session_store import InMemorySessionStore

    def factory():
        calls.append(1)
        return object()  # 会话 CRUD 不依赖 runtime；stub 足够
    return TestClient(
        create_app(
            runtime_factory=factory,
            checkpointer_override=InMemorySaver(),
            session_store_override=InMemorySessionStore(),
            run_store_override=InMemoryRunStore(),
        )
    )


def _create(client: TestClient, user_id: str = "default-user", **metadata) -> dict:
    """经注册表直接建会话（registry 与网关详情/列表共用同一存储）。"""
    app = client.app
    record = app.state.session_registry.create(
        user_id=user_id, metadata=metadata or None,
    )
    return {
        "session_id": record.session_id,
        "thread_id": record.thread_id,
        "user_id": record.user_id,
        "metadata": record.metadata,
    }


def test_bootstrap_runs_once_not_per_request() -> None:
    """重引导只在 startup 发生一次；N 个请求不触发 N 次。"""
    calls: list = []
    with _client_with_counting_factory(calls) as client:
        for _ in range(5):
            _create(client)
            client.get("/sessions")
    assert len(calls) == 1


def test_created_sessions_have_ids() -> None:
    """registry 建会话 → session_id/thread_id/user_id 齐备（agent 侧作用域键）。"""
    with _client_with_counting_factory([]) as client:
        body = _create(client, user_id="alice", topic="demo")
    assert body["session_id"]
    assert body["thread_id"].startswith("thread-")  # agent 侧作用域键格式
    assert body["user_id"] == "alice"


def test_sessions_have_independent_threads() -> None:
    """两个会话各拿独立 thread_id——会话间状态互不污染的前提。"""
    with _client_with_counting_factory([]) as client:
        first = _create(client)
        second = _create(client)
    assert first["thread_id"] != second["thread_id"]
    assert first["session_id"] != second["session_id"]


def test_list_sessions_and_user_filter() -> None:
    with _client_with_counting_factory([]) as client:
        _create(client, user_id="alice")
        _create(client, user_id="bob")
        all_sessions = client.get("/sessions").json()
        alice_only = client.get("/sessions", params={"user_id": "alice"}).json()
    assert len(all_sessions) == 2
    assert len(alice_only) == 1 and alice_only[0]["user_id"] == "alice"


def test_get_session_detail_and_404() -> None:
    with _client_with_counting_factory([]) as client:
        created = _create(client)
        found = client.get(f"/sessions/{created['session_id']}")
        missing = client.get("/sessions/sess-does-not-exist")
    assert found.status_code == 200
    assert found.json()["session_id"] == created["session_id"]
    assert missing.status_code == 404


def test_delete_session_flow() -> None:
    with _client_with_counting_factory([]) as client:
        created = _create(client)
        sid = created["session_id"]
        assert client.delete(f"/sessions/{sid}").status_code == 204
        assert client.get(f"/sessions/{sid}").status_code == 404
        # 重复删除 → 404
        assert client.delete(f"/sessions/{sid}").status_code == 404
        # 删除后列表不再包含
        assert all(s["session_id"] != sid for s in client.get("/sessions").json())


def test_swagger_docs_available() -> None:
    """面试现场打开 /docs 即兴演示——文档页必须可用。"""
    with _client_with_counting_factory([]) as client:
        assert client.get("/docs").status_code == 200
        spec = client.get("/openapi.json").json()
    assert "/sessions" in spec["paths"]


# ---- POST /sessions（fix-tui-smoke-issues：恢复为 TUI 会话注册的轻管理端点）----

def test_post_session_creates_and_lists() -> None:
    """POST → 201 + session_id/thread_id；出现在 GET 列表。"""
    with _client_with_counting_factory([]) as client:
        resp = client.post("/sessions", json={"user_id": "alice", "metadata": {"title": "T"}})
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["session_id"] and body["thread_id"].startswith("thread-")
        assert body["user_id"] == "alice"
        listed = client.get("/sessions", params={"user_id": "alice"}).json()
        assert any(s["session_id"] == body["session_id"] for s in listed)


def test_post_session_with_external_thread_id_is_idempotent() -> None:
    """TUI 注册：携带 thread_id → 两侧同键；重复注册返回既有记录。"""
    with _client_with_counting_factory([]) as client:
        first = client.post(
            "/sessions",
            json={"thread_id": "thread-custom-001", "metadata": {"title": "A"}},
        ).json()
        assert first["thread_id"] == "thread-custom-001"
        second = client.post(
            "/sessions",
            json={"thread_id": "thread-custom-001", "metadata": {"title": "B"}},
        ).json()
        assert second["session_id"] == first["session_id"], "幂等：同 thread 返回既有"
        # 标题保留首建的（不覆盖）
        detail = client.get(f"/sessions/{first['session_id']}").json()
        assert detail["metadata"]["title"] == "A"


def test_registry_find_by_thread() -> None:
    from engram.backend.app.gateway.registry import SessionRegistry

    registry = SessionRegistry()
    record = registry.create(user_id="u", thread_id="thread-x")
    assert registry.find_by_thread("thread-x") is record
    assert registry.find_by_thread("thread-y") is None


def test_list_sessions_ordered_newest_first() -> None:
    from engram.backend.app.gateway.registry import SessionRecord

    with _client_with_counting_factory([]) as client:
        reg = client.app.state.session_registry
        reg._sessions["s1"] = SessionRecord(
            "s1", "t1", "alice", "2026-11-16T09:00:00+08:00", {}
        )
        reg._sessions["s2"] = SessionRecord(
            "s2", "t2", "alice", "2026-11-16T11:00:00+08:00", {}
        )
        reg._sessions["s3"] = SessionRecord(
            "s3", "t3", "alice", "2026-11-16T10:00:00+08:00", {}
        )
        listed = client.get("/sessions", params={"user_id": "alice"}).json()
    assert [item["session_id"] for item in listed] == ["s2", "s3", "s1"]


def test_delete_session_cleans_thread_dirs_and_checkpointer_without_touching_memory(
    tmp_path, monkeypatch, in_memory_gateway_stores
) -> None:
    """DELETE /sessions/{id} 清理本地 thread 目录与 checkpointer 历史，忽略缺失目录并保留长期记忆。"""
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    monkeypatch.chdir(tmp_path)

    checkpointer = MagicMock()
    memory_store = MagicMock()
    logs_root = tmp_path / "custom-logs"
    runtime = SimpleNamespace(
        logs_root=str(logs_root),
        checkpointer=checkpointer,
        capability_registry=SimpleNamespace(memory_provider=SimpleNamespace(store=lambda: memory_store)),
    )

    app = create_app(runtime_factory=lambda: runtime, **in_memory_gateway_stores)
    with TestClient(app) as client:
        sess = client.post("/sessions", json={"thread_id": "thread-del-001"}).json()
        sid = sess["session_id"]
        tid = sess["thread_id"]

        # Create thread artifacts in all 3 candidate locations
        dirs = [
            logs_root / "threads" / tid,
            Path(".engram") / "logs" / "threads" / tid,
            Path(".engram") / "threads" / tid,
        ]
        for d in dirs:
            d.mkdir(parents=True, exist_ok=True)
            (d / "thread-events.jsonl").write_text("{}\n", encoding="utf-8")

        resp = client.delete(f"/sessions/{sid}")
        assert resp.status_code == 204
        for d in dirs:
            assert not d.exists()
        checkpointer.delete_thread.assert_called_once_with(tid)
        # Long-term memory traces must NOT be deleted on session delete
        memory_store.remove.assert_not_called()
        memory_store.remove_partition.assert_not_called()

        # Missing dirs + failing checkpointer still returns 204
        checkpointer.delete_thread.side_effect = RuntimeError("cp transient error")
        sess2 = client.post("/sessions", json={"thread_id": "thread-missing-dir"}).json()
        resp2 = client.delete(f"/sessions/{sess2['session_id']}")
        assert resp2.status_code == 204
