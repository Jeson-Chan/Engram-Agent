"""Phase 2 正式契约锁定回归测试（gateway-contract-lock / Task 3.1）。

覆盖：
1. OpenAPI 核心路由契约快照（防止后续重构无意破坏或暴露未授权高危写路径）
2. 统一结构化错误信封（detail + 稳定 code：400/401/404/409/503）
3. 请求级 runtime_knobs（skill_override/max_loop_steps/reasoning_effort/context_window）隔离透传
4. AsyncGatewayClient 异步流消费、基于 Last-Event-ID 的断线续传与 buffer_truncated 信号
5. resolve_gateway_token 与 TUI 驾驶舱（cockpit.GatewayClient）自动 Bearer Token 鉴权适配
"""

from __future__ import annotations

import asyncio
import os
import socket
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Any, TypedDict

import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages

from engram.backend.agents.config.loader import load_config
from engram.backend.agents.runtime.checkpointer import get_checkpointer, reset_checkpointer
from engram.backend.agents.runtime.run_manager import RunManager
from engram.backend.app.client import (
    AsyncGatewayClient,
    GatewayConnectionError,
    GatewayStreamIncompleteError,
    resolve_gateway_token,
)
from engram.backend.app.client.gateway_supervisor import (
    _atomic_write_restricted_json,
    _get_process_create_time,
)
from engram.backend.app.gateway.main import create_app
from engram.backend.app.gateway.stream_buffer import RunExecutionRegistry
from engram.backend.app.tui.cockpit import GatewayClient as CockpitGatewayClient


class _GraphState(TypedDict):
    messages: Annotated[list[BaseMessage], add_messages]


def _build_capturing_runtime(logs_root: Path, captured: dict[str, Any]):
    cfg = load_config(expert_mode=False)
    cfg = replace(
        cfg,
        runtime=replace(cfg.runtime, logs_root=str(logs_root), max_loop_steps=20, graph_node_multiplier=4),
    )
    rm = RunManager(cfg)
    builder = StateGraph(_GraphState)

    async def node(state: _GraphState, config: RunnableConfig):
        captured["configurable"] = dict(config.get("configurable") or {})
        captured["recursion_limit"] = config.get("recursion_limit")
        return {"messages": [AIMessage(content="knobs-ok", id="m-knobs-1")]}

    builder.add_node("node", node)
    builder.add_edge(START, "node")
    builder.add_edge("node", END)
    graph = builder.compile(checkpointer=get_checkpointer())
    return SimpleNamespace(
        config=cfg,
        run_manager=rm,
        researcher_model_name="default-model",
        leader_agent=SimpleNamespace(graph=graph),
    )


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch):
    reset_checkpointer()
    for key in (
        "ENGRAM_CHECKPOINT_DSN",
        "ENGRAM_PG_DSN",
        "ENGRAM_RUNS_PG_DSN",
        "ENGRAM_GATEWAY_AUTH_TOKEN",
        "ENGRAM_GATEWAY_HOST",
    ):
        monkeypatch.delenv(key, raising=False)
    yield
    reset_checkpointer()


# ---------------------------------------------------------------------------
# 1. OpenAPI 核心路由契约快照
# ---------------------------------------------------------------------------


def test_openapi_locked_contract_routes():
    app = create_app(runtime_factory=lambda: object())
    schema = app.openapi()
    paths = schema["paths"]

    expected_routes = {
        "/health": {"get"},
        "/sessions": {"get", "post"},
        "/sessions/{session_id}": {"get", "patch", "delete"},
        "/sessions/{session_id}/chat": {"post"},
        "/sessions/{session_id}/research": {"post"},
        "/sessions/{session_id}/cancel": {"post"},
        "/sessions/{session_id}/messages": {"get"},
        "/sessions/{session_id}/runs": {"get"},
        "/runs/{run_id}/stream": {"get"},
        "/runs/{run_id}/events": {"get"},
        "/runs/{run_id}/events/raw": {"get"},
        "/runs/{run_id}/report": {"get"},
        "/memory/stats": {"get"},
        "/memory/traces": {"get", "delete"},
        "/status": {"get"},
        "/capabilities": {"get"},
        "/internal/shutdown": {"post"},
    }
    for path, methods in expected_routes.items():
        assert path in paths, f"missing locked route: {path}"
        actual_methods = {m.lower() for m in paths[path].keys()}
        assert methods.issubset(actual_methods), f"route {path} missing methods {methods - actual_methods}"

    assert "/config" in paths
    assert {"get", "put"}.issubset({m.lower() for m in paths["/config"].keys()})

    # 确认未开放未经受控的底层 /env / /mcp 裸端点
    for forbidden in ("/env", "/mcp"):
        assert forbidden not in paths


# ---------------------------------------------------------------------------
# 2. 统一结构化错误信封（detail + code）
# ---------------------------------------------------------------------------


def test_unified_error_envelope_codes(tmp_path, monkeypatch):
    monkeypatch.setenv("ENGRAM_GATEWAY_DB", str(tmp_path / "gw.db"))
    monkeypatch.setenv("ENGRAM_CHECKPOINT_SQLITE_PATH", str(tmp_path / "cp.db"))
    app = create_app(runtime_factory=lambda: None, auth_token="env-tok")
    headers = {"Authorization": "Bearer env-tok"}

    with TestClient(app) as client:
        # 401 unauthorized
        r401 = client.get("/sessions")
        assert r401.status_code == 401
        assert r401.json()["code"] == "unauthorized"
        assert "detail" in r401.json()

        # 404 not_found
        r404 = client.get("/sessions/nonexistent", headers=headers)
        assert r404.status_code == 404
        assert r404.json()["code"] == "not_found"
        assert r404.json()["detail"] == "session not found"

        # 400 invalid_request
        sess = client.post("/sessions", json={}, headers=headers).json()
        r400 = client.patch(
            f"/sessions/{sess['session_id']}", json={"title": "   "}, headers=headers
        )
        assert r400.status_code == 400
        assert r400.json()["code"] == "invalid_request"

        # 503 service_unavailable（runtime 为 None）
        r503 = client.get("/status", headers=headers)
        assert r503.status_code == 503
        assert r503.json()["code"] == "service_unavailable"


# ---------------------------------------------------------------------------
# 3. 请求级 runtime_knobs 隔离透传
# ---------------------------------------------------------------------------


def test_request_level_runtime_knobs_isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("ENGRAM_GATEWAY_DB", str(tmp_path / "gw.db"))
    monkeypatch.setenv("ENGRAM_CHECKPOINT_SQLITE_PATH", str(tmp_path / "cp.db"))
    captured: dict[str, Any] = {}
    app = create_app(
        runtime_factory=lambda: _build_capturing_runtime(tmp_path / "logs", captured),
        auth_token="k-tok",
    )
    headers = {"Authorization": "Bearer k-tok"}

    with TestClient(app) as client:
        sess = client.post("/sessions", json={"user_id": "u1"}, headers=headers).json()
        sid = sess["session_id"]

        resp = client.post(
            f"/sessions/{sid}/chat",
            json={
                "message": "test knobs",
                "skill_override": ["alpha-skill"],
                "max_loop_steps": 7,
                "reasoning_effort": "high",
                "context_window": 64000,
            },
            headers=headers,
        )
        assert resp.status_code == 200
        assert "knobs-ok" in resp.text

        assert captured["configurable"]["skill_override"] == ["alpha-skill"]
        assert captured["configurable"]["reasoning_effort"] == "high"
        assert captured["configurable"]["context_window"] == 64000
        assert captured["recursion_limit"] == 7 * 4

        # 网关全局默认未被篡改
        assert app.state.runtime.config.runtime.max_loop_steps == 20


# ---------------------------------------------------------------------------
# 4. AsyncGatewayClient 异步流、断线续传与 buffer_truncated
# ---------------------------------------------------------------------------


def test_async_gateway_client_stream_resume_and_truncated(tmp_path, monkeypatch):
    monkeypatch.setenv("ENGRAM_GATEWAY_DB", str(tmp_path / "gw.db"))
    monkeypatch.setenv("ENGRAM_CHECKPOINT_SQLITE_PATH", str(tmp_path / "cp.db"))
    captured: dict[str, Any] = {}
    app = create_app(
        runtime_factory=lambda: _build_capturing_runtime(tmp_path / "logs", captured),
        auth_token="async-tok",
    )

    async def _scenario():
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://testserver",
                headers={"Authorization": "Bearer async-tok"},
            ) as raw_client:
                async with AsyncGatewayClient(
                    "http://testserver", token="async-tok", client=raw_client
                ) as gw:
                    health = await gw.health()
                    assert health["ready"] is True

                    sess = await gw.create_session(user_id="async-u")
                    sid = sess["session_id"]

                    # 1. 消费完整异步 SSE 流
                    frames = [
                        f
                        async for f in gw.stream_chat(
                            sid,
                            message="hello async",
                            skill_override=["s1"],
                            max_loop_steps=6,
                        )
                    ]
                    assert frames[0].event == "run_started"
                    assert frames[-1].event == "done"
                    run_id = frames[0].data["run_id"]
                    assert frames[0].event_id == f"{run_id}:1"

                    # 2. 基于 Last-Event-ID 续传
                    resumed = [
                        f
                        async for f in gw.resume_stream(
                            run_id, last_event_id=f"{run_id}:1"
                        )
                    ]
                    assert len(resumed) == len(frames) - 1
                    assert [f.data["seq"] for f in resumed] == [
                        f.data["seq"] for f in frames[1:]
                    ]

                    # 3. 缓冲裁剪时收到 buffer_truncated 信号
                    small_reg = RunExecutionRegistry(max_buffer_events=2)
                    app.state.execution_registry = small_reg
                    active = small_reg.register(
                        run_id="run-small-buf", session_id=sid, thread_id=sess["thread_id"]
                    )
                    for i in range(5):
                        active.buffer.append("answer", {"content": f"c{i}"})
                    active.buffer.close()

                    trunc_frames = [
                        f
                        async for f in gw.resume_stream(
                            "run-small-buf", last_event_id="run-small-buf:1"
                        )
                    ]
                    assert trunc_frames[0].event == "buffer_truncated"
                    assert trunc_frames[0].data["action"] == "reload_from_snapshot"
                    assert [f.data["seq"] for f in trunc_frames[1:]] == [4, 5]

    asyncio.run(_scenario())


# ---------------------------------------------------------------------------
# 5. resolve_gateway_token 与 TUI 驾驶舱鉴权适配
# ---------------------------------------------------------------------------


def test_tui_cockpit_auto_authenticates_from_runtime_state(tmp_path, monkeypatch):
    monkeypatch.setenv("ENGRAM_GATEWAY_DB", str(tmp_path / "gw.db"))
    monkeypatch.setenv("ENGRAM_CHECKPOINT_SQLITE_PATH", str(tmp_path / "cp.db"))
    secret = "cockpit-local-256bit-token"
    app = create_app(runtime_factory=lambda: object(), auth_token=secret)

    # 启动临时真实回环端口
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])

    import uvicorn

    uv_server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=uv_server.run, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}"

    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        try:
            r = httpx.get(f"{url}/health", timeout=0.5, trust_env=False)
            if r.status_code == 200:
                break
        except httpx.HTTPError:
            pass
        time.sleep(0.05)

    try:
        runtime_dir = tmp_path / ".engram"
        # 无状态文件且无环境变量时：resolve_gateway_token 返回 None，驾驶舱请求被 401 拦截返 None
        assert resolve_gateway_token(url, runtime_dir=runtime_dir) is None
        cockpit_unauth = CockpitGatewayClient(base_url=url, runtime_dir=runtime_dir)
        assert cockpit_unauth.sessions() is None

        # 写入受限 ACL 状态文件（PID 为当前存活进程）→ 自动解析 Token 并通过全部驾驶舱操作
        _atomic_write_restricted_json(
            runtime_dir / "gateway.runtime.json",
            {
                "pid": os.getpid(),
                "process_create_time": _get_process_create_time(os.getpid()),
                "instance_id": app.state.instance_id,
                "url": url,
                "managed": True,
                "token": secret,
                "leases": [],
            },
        )
        assert resolve_gateway_token(url, runtime_dir=runtime_dir) == secret

        cockpit = CockpitGatewayClient(base_url=url, runtime_dir=runtime_dir)
        created = cockpit.create_session(thread_id="t-cockpit", title="Cockpit Title")
        assert created is not None
        sid = created["session_id"]

        listed = cockpit.sessions()
        assert listed is not None and any(item["session_id"] == sid for item in listed)

        renamed = cockpit.patch_session(sid, "Renamed Title")
        assert renamed is not None and renamed["metadata"]["title"] == "Renamed Title"

        assert cockpit.delete_session(sid) is True
    finally:
        uv_server.should_exit = True
        thread.join(timeout=5.0)


# ---------------------------------------------------------------------------
# 6. 审查补强回归：终态后异常、续传耗尽显式报错、500/422 信封、PG SessionStore 重复 lifespan 与失败清理
# ---------------------------------------------------------------------------


def test_async_client_raises_on_connection_error_after_terminal_and_resume_exhaustion():
    """验证高优先级与中优先级流边界：
    1. 收到 done 终态帧后若连接/协议异常，绝不静默成功，必须抛出 GatewayConnectionError；
    2. 服务端不断返回非终态流耗尽 max_resume_attempts，必须抛出 GatewayStreamIncompleteError。
    """

    class _FakeStreamResp:
        def __init__(self, lines: list[str], *, fail_after: bool = False, run_id: str = "run-edge"):
            self.status_code = 200
            self.headers = {"X-Run-Id": run_id}
            self._lines = lines
            self._fail_after = fail_after

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_lines(self):
            for ln in self._lines:
                yield ln
            if self._fail_after:
                raise httpx.ReadError("connection reset after frame")

    class _FakeAsyncClient:
        def __init__(self, responses):
            self._responses = list(responses)
            self.calls = 0

        def stream(self, method, url, **kwargs):
            self.calls += 1
            return self._responses.pop(0)

    async def _case_error_after_done():
        fake = _FakeAsyncClient([
            _FakeStreamResp(
                [
                    "id: run-edge:1",
                    "event: done",
                    'data: {"seq": 1, "run_id": "run-edge", "type": "done"}',
                    "",
                ],
                fail_after=True,
            )
        ])
        gw = AsyncGatewayClient("http://testserver", client=fake)  # type: ignore[arg-type]
        seen = []
        with pytest.raises(GatewayConnectionError, match="after terminal event"):
            async for f in gw.stream_chat("s1", message="hi", auto_resume=True):
                seen.append(f.event)
        assert seen == ["done"]
        assert fake.calls == 1

    async def _case_resume_exhausted_non_terminal():
        non_term = [
            "id: run-edge:1",
            "event: answer",
            'data: {"seq": 1, "run_id": "run-edge", "type": "answer", "content": "part"}',
            "",
        ]
        # 首次流 + 2 次续传均未返回终态 → 抛出 GatewayStreamIncompleteError
        fake = _FakeAsyncClient([
            _FakeStreamResp(non_term),
            _FakeStreamResp(non_term),
            _FakeStreamResp(non_term),
        ])
        gw = AsyncGatewayClient("http://testserver", client=fake)  # type: ignore[arg-type]
        with pytest.raises(GatewayStreamIncompleteError) as exc_info:
            async for _ in gw.stream_chat("s1", message="hi", auto_resume=True, max_resume_attempts=2):
                pass
        assert exc_info.value.attempts == 2
        assert fake.calls == 3

    asyncio.run(_case_error_after_done())
    asyncio.run(_case_resume_exhausted_non_terminal())


def test_validation_422_and_unhandled_500_safe_envelopes(tmp_path, monkeypatch):
    monkeypatch.setenv("ENGRAM_GATEWAY_DB", str(tmp_path / "gw.db"))
    monkeypatch.setenv("ENGRAM_CHECKPOINT_SQLITE_PATH", str(tmp_path / "cp.db"))
    app = create_app(runtime_factory=lambda: object(), auth_token="e-tok")

    @app.get("/_test_boom")
    def _boom():
        raise RuntimeError("secret-dsn-password-should-never-leak")

    headers = {"Authorization": "Bearer e-tok"}
    with TestClient(app, raise_server_exceptions=False) as client:
        # 422 validation_error
        r422 = client.post("/sessions/s1/chat", json={"max_loop_steps": 0}, headers=headers)
        assert r422.status_code == 422
        assert r422.json()["code"] == "validation_error"

        # 500 internal_error（脱敏，绝不泄漏异常细节）
        r500 = client.get("/_test_boom", headers=headers)
        assert r500.status_code == 500
        assert r500.json() == {"detail": "internal server error", "code": "internal_error"}
        assert "secret-dsn-password" not in r500.text


def test_pg_session_store_lifespan_failure_cleanup_and_repeated_lifespan(monkeypatch):
    """验证 PG SessionStore：
    1. 构造期不提前创建 SQLite 文件；
    2. 后续启动失败时关闭已建 PGSessionStore 并恢复原始 registry；
    3. 重复进入 lifespan 幂等安全，不误关旧 store。
    """
    import engram.backend.agents.runtime.pg_run_store as runs_mod
    import engram.backend.app.gateway.main as gw_mod
    import engram.backend.app.gateway.session_store as session_mod

    events: list[str] = []

    class _FakeSaver:
        pass

    async def _fake_create_cp(dsn=None):
        events.append("cp_open")
        return _FakeSaver()

    async def _fake_close_cp(saver):
        events.append("cp_close")

    class _FakePGSessionStore:
        def __init__(self, dsn):
            events.append("pg_sess_open")

        def load_all(self):
            return []

        def close(self):
            events.append("pg_sess_close")

    class _FailRunStore:
        def __init__(self, dsn):
            raise RuntimeError("runs db down")

    class _OkRunStore:
        def __init__(self, dsn):
            events.append("run_open")

        def mark_stale_running_as_error(self, error="gateway_restarted"):
            return 0

        def close(self):
            events.append("run_close")

    monkeypatch.setenv("ENGRAM_CHECKPOINT_DSN", "postgresql://fake")
    monkeypatch.setattr(gw_mod, "create_pg_checkpointer", _fake_create_cp)
    monkeypatch.setattr(gw_mod, "close_pg_checkpointer", _fake_close_cp)
    monkeypatch.setattr(session_mod, "PGSessionStore", _FakePGSessionStore)

    app = create_app(runtime_factory=lambda: object())
    # 构造期为轻量 InMemorySessionStore，未打开 SQLite
    assert isinstance(app.state.session_registry._store, session_mod.InMemorySessionStore)
    initial_registry = app.state.session_registry

    # 1. 启动中途失败：清理 PGSessionStore 并恢复 initial_registry
    monkeypatch.setattr(runs_mod, "PGRunStore", _FailRunStore)
    with pytest.raises(RuntimeError, match="runs db down"):
        with TestClient(app):
            pass
    assert app.state.session_registry is initial_registry
    assert "pg_sess_open" in events and "pg_sess_close" in events and "cp_close" in events

    # 2. 重复进入 lifespan 两次均成功且正常清理回滚
    events.clear()
    monkeypatch.setattr(runs_mod, "PGRunStore", _OkRunStore)
    for _ in range(2):
        with TestClient(app) as client:
            assert isinstance(app.state.session_registry._store, _FakePGSessionStore)
            assert client.get("/health").status_code == 200
        assert app.state.session_registry is initial_registry
    assert events.count("pg_sess_open") == 2
    assert events.count("pg_sess_close") == 2
