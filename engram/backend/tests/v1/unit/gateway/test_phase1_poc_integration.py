"""Phase 1 Go/No-Go 原型集成测试（Task 4.1）。

覆盖：
1. 闭合安全边界中间件（非回环默认拒绝 401、Bearer Token 校验、/health 公开无密钥）
2. SqliteRunStore 约束（busy_timeout=5000、journal_mode=delete、user_version 迁移前 .bak 备份、PG 不可达绝不静默降级）
3. 会话创建 -> SSE 对话 -> 单调 seq -> 幂等 idempotency_key 附着与 409 冲突
4. 断线 Last-Event-ID / after_seq 续传与缓冲淘汰 buffer_truncated 信号
5. 取消与完成竞争的原子终态锁（先入终态者胜出，不被覆写）
6. 网关重启后恢复会话、AsyncSqliteSaver 消息与 RunStore 记录（含崩溃遗留 running -> error 自愈）
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Any, TypedDict

import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, BaseMessage
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages

from engram.backend.agents.config.loader import load_config
from engram.backend.agents.runtime.checkpointer import get_checkpointer, reset_checkpointer
from engram.backend.agents.runtime.run_manager import RunManager
from engram.backend.agents.runtime.run_store import SqliteRunStore, build_run_store
from engram.backend.app.gateway.main import create_app
from engram.backend.app.gateway.stream_buffer import RunStreamBuffer


class _ChatState(TypedDict):
    messages: Annotated[list[BaseMessage], add_messages]


def _build_stub_runtime(
    logs_root: Path,
    *,
    reply_text: str = "hello from gateway",
    delay: float = 0.0,
    started_event: asyncio.Event | None = None,
    gate_event: asyncio.Event | None = None,
    expert_mode: bool = False,
):
    """构造使用全局 Checkpointer（AsyncSqliteSaver / AsyncPostgresSaver）的真实 StateGraph stub runtime。"""
    cfg = load_config(expert_mode=expert_mode)
    from dataclasses import replace

    cfg = replace(
        cfg,
        runtime=replace(
            cfg.runtime,
            logs_root=str(logs_root),
            expert_mode=expert_mode,
        ),
    )
    run_manager = RunManager(cfg)

    builder = StateGraph(_ChatState)

    async def responder(state: _ChatState) -> _ChatState:
        if started_event is not None:
            started_event.set()
        if gate_event is not None:
            await gate_event.wait()
        if delay > 0:
            await asyncio.sleep(delay)
        last_user = state["messages"][-1].content if state["messages"] else ""
        return {
            "messages": [
                AIMessage(content=f"{reply_text}: {last_user}", id=f"ai-{len(state['messages'])}")
            ]
        }

    builder.add_node("responder", responder)
    builder.add_edge(START, "responder")
    builder.add_edge("responder", END)
    graph = builder.compile(checkpointer=get_checkpointer())

    return SimpleNamespace(
        config=cfg,
        run_manager=run_manager,
        researcher_model_name="stub-model",
        leader_agent=SimpleNamespace(graph=graph),
    )


def _parse_sse(text: str) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    ev_type = "message"
    ev_id = None
    data_lines: list[str] = []
    for raw in text.splitlines():
        if not raw:
            if data_lines:
                frames.append({
                    "id": ev_id,
                    "event": ev_type,
                    "data": json.loads("\n".join(data_lines)),
                })
            ev_type = "message"
            ev_id = None
            data_lines = []
            continue
        k, sep, v = raw.partition(":")
        if not sep:
            continue
        v = v[1:] if v.startswith(" ") else v
        if k == "event":
            ev_type = v
        elif k == "id":
            ev_id = v
        elif k == "data":
            data_lines.append(v)
    if data_lines:
        frames.append({
            "id": ev_id,
            "event": ev_type,
            "data": json.loads("\n".join(data_lines)),
        })
    return frames


@pytest.fixture(autouse=True)
def _clean_env_and_cp(monkeypatch):
    reset_checkpointer()
    monkeypatch.delenv("ENGRAM_CHECKPOINT_DSN", raising=False)
    monkeypatch.delenv("ENGRAM_PG_DSN", raising=False)
    monkeypatch.delenv("ENGRAM_RUNS_PG_DSN", raising=False)
    monkeypatch.delenv("ENGRAM_GATEWAY_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("ENGRAM_GATEWAY_HOST", raising=False)
    yield
    reset_checkpointer()


# ---------------------------------------------------------------------------
# 1. 闭合安全边界中间件
# ---------------------------------------------------------------------------


class TestAuthBoundary:
    def test_non_loopback_without_token_is_fail_closed_401(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ENGRAM_GATEWAY_DB", str(tmp_path / "gw.db"))
        monkeypatch.setenv("ENGRAM_CHECKPOINT_SQLITE_PATH", str(tmp_path / "cp.db"))
        app = create_app(
            runtime_factory=lambda: _build_stub_runtime(tmp_path / "logs"),
            bind_host="0.0.0.0",
            auth_token="",
        )
        with TestClient(app) as client:
            health = client.get("/health")
            assert health.status_code == 200
            body = health.json()
            assert body["service"] == "engram-gateway"
            assert body["instance_id"]
            assert body["ready"] is True

            # 所有非 /health 端点一律 401
            r = client.get("/sessions")
            assert r.status_code == 401
            assert r.json()["code"] == "unauthorized"

    def test_non_loopback_with_token_requires_matching_bearer(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ENGRAM_GATEWAY_DB", str(tmp_path / "gw.db"))
        monkeypatch.setenv("ENGRAM_CHECKPOINT_SQLITE_PATH", str(tmp_path / "cp.db"))
        secret = "tok-super-secret-256bit"
        app = create_app(
            runtime_factory=lambda: _build_stub_runtime(tmp_path / "logs"),
            bind_host="0.0.0.0",
            auth_token=secret,
        )
        with TestClient(app) as client:
            assert client.get("/health").status_code == 200
            assert client.get("/sessions").status_code == 401
            assert client.get(
                "/sessions", headers={"Authorization": "Bearer wrong-token"}
            ).status_code == 401
            ok = client.get(
                "/sessions", headers={"Authorization": f"Bearer {secret}"}
            )
            assert ok.status_code == 200
            # 响应中绝不泄漏 Token 明文
            assert secret not in ok.text
            assert secret not in client.get("/health").text

    def test_loopback_with_token_enforces_bearer(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ENGRAM_GATEWAY_DB", str(tmp_path / "gw.db"))
        monkeypatch.setenv("ENGRAM_CHECKPOINT_SQLITE_PATH", str(tmp_path / "cp.db"))
        secret = "loopback-instance-token"
        app = create_app(
            runtime_factory=lambda: _build_stub_runtime(tmp_path / "logs"),
            bind_host="127.0.0.1",
            auth_token=secret,
        )
        with TestClient(app) as client:
            assert client.get("/sessions").status_code == 401
            assert client.get(
                "/sessions", headers={"Authorization": f"Bearer {secret}"}
            ).status_code == 200

    def test_compose_and_bare_uvicorn_0_0_0_0_cannot_bypass_auth(self, tmp_path, monkeypatch):
        """验证 Compose 入口配置与裸 uvicorn --host 0.0.0.0（未设 ENGRAM_GATEWAY_HOST）均 Fail-closed 401。"""
        import yaml
        from engram.backend.app.gateway.auth import resolve_auth_config

        # 1. docker-compose.yml 必须走受控入口并显式注入 ENGRAM_GATEWAY_HOST 与 /health 探活
        compose_path = Path(__file__).resolve().parents[6] / "docker-compose.yml"
        compose = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
        gw_svc = compose["services"]["gateway"]
        assert gw_svc["entrypoint"] == ["python", "-m"]
        assert gw_svc["command"] == ["engram.backend.app.gateway"]
        env_list = gw_svc["environment"]
        assert any(str(item).startswith("ENGRAM_GATEWAY_HOST=0.0.0.0") for item in env_list)
        # .env 通过 env_file 注入 ENGRAM_GATEWAY_AUTH_TOKEN，environment 不得用 ${...:-} 覆写成空串
        assert not any(str(item).startswith("ENGRAM_GATEWAY_AUTH_TOKEN=") for item in env_list)
        assert any(
            isinstance(item, dict) and item.get("path") == ".env"
            for item in gw_svc.get("env_file", [])
        )
        assert any("/health" in str(x) for x in gw_svc["healthcheck"]["test"])

        # 2. 即使裸 uvicorn --host 0.0.0.0 启动且未设 ENGRAM_GATEWAY_HOST，resolve_auth_config 仍判定非回环
        cfg_argv = resolve_auth_config(
            argv=["engram.backend.app.gateway.main:app", "--host", "0.0.0.0", "--port", "8000"]
        )
        assert cfg_argv.is_loopback is False
        assert cfg_argv.auth_required is True

        # 3. 容器内 ENGRAM_DOCKER=1 且未设 host/token 时同样 Fail-closed 401
        monkeypatch.setenv("ENGRAM_DOCKER", "1")
        cfg_docker = resolve_auth_config(argv=[])
        assert cfg_docker.is_loopback is False
        assert cfg_docker.auth_required is True
        monkeypatch.delenv("ENGRAM_DOCKER", raising=False)

        # 4. 纵深防御：即使 app 配置为 127.0.0.1 且无 token，若 ASGI scope 实际监听 0.0.0.0，
        # 中间件依然拒绝所有非 /health 请求返回 401
        monkeypatch.setenv("ENGRAM_GATEWAY_DB", str(tmp_path / "gw.db"))
        monkeypatch.setenv("ENGRAM_CHECKPOINT_SQLITE_PATH", str(tmp_path / "cp.db"))
        app = create_app(
            runtime_factory=lambda: _build_stub_runtime(tmp_path / "logs"),
            bind_host="127.0.0.1",
            auth_token="",
        )

        async def _check_scope():
            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app, client=("192.168.1.50", 54321))
                async with httpx.AsyncClient(
                    transport=transport, base_url="http://0.0.0.0:8000"
                ) as client:
                    assert (await client.get("/health")).status_code == 200
                    assert (await client.get("/sessions")).status_code == 401
                    assert (await client.post("/sessions", json={})).status_code == 401

        asyncio.run(_check_scope())


# ---------------------------------------------------------------------------
# 2. SqliteRunStore 约束 & PG 故障绝不静默降级
# ---------------------------------------------------------------------------


class TestRunStoreContracts:
    def test_sqlite_run_store_pragmas_and_bak_before_migration(self, tmp_path):
        db = tmp_path / "gateway.db"
        # 模拟遗留 v0 数据库（已有表但 user_version == 0）
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE legacy_marker (id INTEGER PRIMARY KEY)")
        conn.commit()
        conn.close()

        store = SqliteRunStore(db)
        try:
            assert store._conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
            assert store._conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
            assert store._conn.execute("PRAGMA user_version").fetchone()[0] == 1
        finally:
            store.close()

        # 升级迁移前自动生成 .bak 备份
        assert (tmp_path / "gateway.db.bak").is_file()
        assert (tmp_path / "gateway.db.v0.bak").is_file()

    def test_pg_unreachable_never_falls_back_to_sqlite(self):
        # 显式配置不可达 PG DSN 时直接报错，绝不静默返回 SqliteRunStore
        with pytest.raises(Exception):
            build_run_store(pg_dsn="postgresql://invalid:invalid@127.0.0.1:1/nonexistent?connect_timeout=1")


# ---------------------------------------------------------------------------
# 3. SSE 执行、幂等附着、409 冲突、Last-Event-ID 续传、buffer_truncated
# ---------------------------------------------------------------------------


class TestStreamAndRecovery:
    def test_sse_monotonic_seq_and_last_event_id_replay(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ENGRAM_GATEWAY_DB", str(tmp_path / "gw.db"))
        monkeypatch.setenv("ENGRAM_CHECKPOINT_SQLITE_PATH", str(tmp_path / "cp.db"))
        app = create_app(
            runtime_factory=lambda: _build_stub_runtime(tmp_path / "logs", reply_text="reply"),
            auth_token="t1",
        )
        headers = {"Authorization": "Bearer t1"}
        with TestClient(app) as client:
            sess = client.post("/sessions", json={"user_id": "u1"}, headers=headers).json()
            sid = sess["session_id"]

            resp = client.post(
                f"/sessions/{sid}/chat",
                json={"message": "ping"},
                headers=headers,
            )
            assert resp.status_code == 200
            run_id = resp.headers["X-Run-Id"]
            frames = _parse_sse(resp.text)
            assert len(frames) >= 2

            seqs = [f["data"]["seq"] for f in frames]
            assert seqs == list(range(1, len(frames) + 1))
            assert frames[0]["event"] == "run_started"
            assert frames[-1]["event"] == "done"
            assert frames[-1]["id"] == f"{run_id}:{seqs[-1]}"

            # 模拟客户端在 seq=1 后断线，携带 Last-Event-ID 重连 GET /runs/{run_id}/stream
            replay = client.get(
                f"/runs/{run_id}/stream",
                headers={**headers, "Last-Event-ID": f"{run_id}:1"},
            )
            assert replay.status_code == 200
            replay_frames = _parse_sse(replay.text)
            replay_seqs = [f["data"]["seq"] for f in replay_frames]
            assert replay_seqs == seqs[1:]

    def test_buffer_truncated_signal_when_evicted(self):
        async def _scenario():
            buf = RunStreamBuffer("run-trunc", max_events=3)
            for i in range(6):
                buf.append("answer", {"content": f"chunk-{i}"})
            buf.close()
            # 缓冲区仅剩 seq 4, 5, 6；客户端请求 after_seq=1 应先收到 buffer_truncated
            chunks = [c async for c in buf.subscribe(after_seq=1)]
            frames = _parse_sse("".join(chunks))
            assert frames[0]["event"] == "buffer_truncated"
            assert frames[0]["data"]["action"] == "reload_from_snapshot"
            assert frames[0]["data"]["min_available_seq"] == 4
            assert [f["data"]["seq"] for f in frames[1:]] == [4, 5, 6]

        asyncio.run(_scenario())

    def test_subscribe_no_lost_wakeup_when_appended_during_yield_pause(self):
        """确定性回归测试：消费者在首帧 yield 暂停期间，生产者追加新帧（不 close），
        消费者恢复后无需额外事件即可立即收到该帧，绝不挂死。"""
        async def _scenario():
            buf = RunStreamBuffer("run-race")
            buf.append("run_started", {"step": 1})

            sub = buf.subscribe(after_seq=0)
            # 1. 消费者取出首帧并暂停在 yield 处
            first_raw = await asyncio.wait_for(anext(sub), timeout=0.5)
            first = _parse_sse(first_raw)[0]
            assert first["data"]["seq"] == 1

            # 2. 暂停期间生产者追加第二帧（故意不 close，也不发第三帧）
            buf.append("answer", {"content": "arrived-while-paused"})

            # 3. 消费者恢复：若存在丢唤醒竞态此处会超时挂住；修复后立即拿到 seq=2
            second_raw = await asyncio.wait_for(anext(sub), timeout=0.5)
            second = _parse_sse(second_raw)[0]
            assert second["data"]["seq"] == 2
            assert second["data"]["content"] == "arrived-while-paused"

            # 4. 正常收尾
            buf.append("done", {"content": "ok"})
            buf.close()
            third_raw = await asyncio.wait_for(anext(sub), timeout=0.5)
            assert _parse_sse(third_raw)[0]["event"] == "done"
            with pytest.raises(StopAsyncIteration):
                await asyncio.wait_for(anext(sub), timeout=0.5)

        asyncio.run(_scenario())

    def test_concurrent_conflict_409_and_idempotency_attach(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ENGRAM_GATEWAY_DB", str(tmp_path / "gw.db"))
        monkeypatch.setenv("ENGRAM_CHECKPOINT_SQLITE_PATH", str(tmp_path / "cp.db"))

        async def _scenario():
            started = asyncio.Event()
            gate = asyncio.Event()
            app = create_app(
                runtime_factory=lambda: _build_stub_runtime(
                    tmp_path / "logs",
                    reply_text="slow-ok",
                    started_event=started,
                    gate_event=gate,
                ),
                auth_token="tok",
            )
            headers = {"Authorization": "Bearer tok"}
            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(
                    transport=transport, base_url="http://testserver", headers=headers
                ) as client:
                    sess = (await client.post("/sessions", json={"user_id": "u1"})).json()
                    sid = sess["session_id"]

                    async def _consume(idem_key: str | None):
                        body = {"message": "first"}
                        if idem_key is not None:
                            body["idempotency_key"] = idem_key
                        async with client.stream("POST", f"/sessions/{sid}/chat", json=body) as r:
                            text = (await r.aread()).decode("utf-8")
                            return r.status_code, r.headers.get("X-Run-Id"), text

                    t1 = asyncio.create_task(_consume("idem-1"))
                    await asyncio.wait_for(started.wait(), timeout=3.0)

                    # 无幂等键的新请求必须返回 409 Conflict
                    conflict = await client.post(
                        f"/sessions/{sid}/chat", json={"message": "second"}
                    )
                    assert conflict.status_code == 409
                    assert conflict.json()["code"] == "run_already_active"

                    # 携带相同 idempotency_key 附着同一活跃 run，不二次执行
                    t2 = asyncio.create_task(_consume("idem-1"))
                    await asyncio.sleep(0.05)
                    gate.set()

                    code1, rid1, text1 = await t1
                    code2, rid2, text2 = await t2
                    assert code1 == 200 and code2 == 200
                    assert rid1 == rid2
                    assert "slow-ok" in text1 and "slow-ok" in text2

                    runs = (await client.get(f"/sessions/{sid}/runs")).json()
                    assert len(runs) == 1

        asyncio.run(_scenario())

    def test_cancel_beats_completion_atomic_terminal_lock(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ENGRAM_GATEWAY_DB", str(tmp_path / "gw.db"))
        monkeypatch.setenv("ENGRAM_CHECKPOINT_SQLITE_PATH", str(tmp_path / "cp.db"))

        async def _scenario():
            started = asyncio.Event()
            gate = asyncio.Event()
            app = create_app(
                runtime_factory=lambda: _build_stub_runtime(
                    tmp_path / "logs",
                    reply_text="should-not-win",
                    started_event=started,
                    gate_event=gate,
                ),
                auth_token="tok",
            )
            headers = {"Authorization": "Bearer tok"}
            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(
                    transport=transport, base_url="http://testserver", headers=headers
                ) as client:
                    sess = (await client.post("/sessions", json={"user_id": "u1"})).json()
                    sid = sess["session_id"]

                    async def _stream_chat():
                        async with client.stream(
                            "POST", f"/sessions/{sid}/chat", json={"message": "cancel-me"}
                        ) as r:
                            return r.headers.get("X-Run-Id"), (await r.aread()).decode("utf-8")

                    chat_task = asyncio.create_task(_stream_chat())
                    await asyncio.wait_for(started.wait(), timeout=3.0)

                    # 客户端抢先取消，随后释放 gate 模拟完成路径竞争
                    cancel_resp = await client.post(f"/sessions/{sid}/cancel")
                    assert cancel_resp.status_code == 200
                    cancel_body = cancel_resp.json()
                    assert cancel_body["cancelled"] is True
                    assert cancel_body["status"] == "cancelled"

                    gate.set()
                    run_id, sse_text = await chat_task
                    frames = _parse_sse(sse_text)
                    assert frames[-1]["event"] == "cancelled"

                    # 终态必须锁定为 cancelled，绝不被后续收尾覆写为 success
                    runs = (await client.get(f"/sessions/{sid}/runs")).json()
                    assert len(runs) == 1
                    assert runs[0]["run_id"] == run_id
                    assert runs[0]["status"] == "cancelled"

        asyncio.run(_scenario())


# ---------------------------------------------------------------------------
# 4. 网关重启恢复（本地 SQLite 端到端 + 崩溃遗留 running 自愈）
# ---------------------------------------------------------------------------


class TestGatewayRestartRecovery:
    def test_restart_recovers_sessions_messages_runs_and_heals_stale_running(
        self, tmp_path, monkeypatch
    ):
        gw_db = tmp_path / "gateway.db"
        cp_db = tmp_path / "checkpoints.db"
        logs_root = tmp_path / "logs"
        monkeypatch.setenv("ENGRAM_GATEWAY_DB", str(gw_db))
        monkeypatch.setenv("ENGRAM_CHECKPOINT_SQLITE_PATH", str(cp_db))
        headers = {"Authorization": "Bearer restart-tok"}

        # --- 进程 1：创建会话、完成一轮 SSE research，并写入一条模拟崩溃遗留的 running 记录 ---
        app1 = create_app(
            runtime_factory=lambda: _build_stub_runtime(logs_root, reply_text="persisted-answer"),
            auth_token="restart-tok",
        )
        with TestClient(app1) as c1:
            sess = c1.post("/sessions", json={"user_id": "alice"}, headers=headers).json()
            sid = sess["session_id"]
            tid = sess["thread_id"]

            r = c1.post(
                f"/sessions/{sid}/research",
                json={"message": "remember this"},
                headers=headers,
            )
            assert r.status_code == 200
            run_id = r.headers["X-Run-Id"]

            # 注入一条崩溃遗留的 running 记录
            app1.state.run_store.upsert({
                "run_id": "run-crashed-001",
                "thread_id": tid,
                "user_id": "alice",
                "status": "running",
                "created_at": "2026-12-04T10:00:00+08:00",
                "updated_at": "2026-12-04T10:00:01+08:00",
                "started_at": "2026-12-04T10:00:01+08:00",
            })

        # --- 进程 2（模拟完整重启）：全新 create_app，共享同一 SQLite DB 与 Checkpoint DB ---
        reset_checkpointer()
        app2 = create_app(
            runtime_factory=lambda: _build_stub_runtime(logs_root, reply_text="after-restart"),
            auth_token="restart-tok",
        )
        with TestClient(app2) as c2:
            # 1. Session 完整恢复
            sessions = c2.get("/sessions", headers=headers).json()
            assert any(s["session_id"] == sid for s in sessions)

            # 2. Checkpointer 消息完整恢复
            msgs = c2.get(f"/sessions/{sid}/messages", headers=headers).json()
            contents = [m["content"] for m in msgs]
            assert any("remember this" in c for c in contents)
            assert any("persisted-answer" in c for c in contents)

            # 3. Run 记录完整恢复，且崩溃遗留 running 自动自愈为 error (gateway_restarted)
            runs = {item["run_id"]: item for item in c2.get(f"/sessions/{sid}/runs", headers=headers).json()}
            assert runs[run_id]["status"] == "success"
            assert runs["run-crashed-001"]["status"] == "error"
            assert runs["run-crashed-001"]["error"] == "gateway_restarted"

            # 4. 持久化事件与报告下载恢复
            raw_events = c2.get(f"/runs/{run_id}/events/raw", headers=headers)
            assert raw_events.status_code == 200
            assert "run.finished" in raw_events.text

            report = c2.get(f"/runs/{run_id}/report", headers=headers)
            assert report.status_code == 200
            assert "persisted-answer" in report.text

            # 5. 重启后对已落盘旧 run 重连 stream，返回 buffer_truncated 提示回查快照
            stream_after_restart = c2.get(f"/runs/{run_id}/stream", headers=headers)
            assert stream_after_restart.status_code == 200
            frames = _parse_sse(stream_after_restart.text)
            assert frames[0]["event"] == "buffer_truncated"
            assert frames[0]["data"]["action"] == "reload_from_snapshot"

    def test_pg_restart_recovers_sessions_messages_runs_and_heals_stale_running(
        self, tmp_path, monkeypatch
    ):
        """真实 Postgres 端到端恢复测试（需 ENGRAM_TEST_PG_DSN）：
        验证 PGSessionStore + PGRunStore + AsyncPostgresSaver 跨网关重启完整恢复与自愈。"""
        import os
        import uuid

        pg_dsn = os.environ.get("ENGRAM_TEST_PG_DSN", "").strip()
        if not pg_dsn:
            pytest.skip("ENGRAM_TEST_PG_DSN not set; live Postgres required")

        from engram.backend.app.gateway.entry import ensure_compatible_loop_policy
        from engram.backend.app.gateway.session_store import PGSessionStore

        ensure_compatible_loop_policy()
        monkeypatch.setenv("ENGRAM_CHECKPOINT_DSN", pg_dsn)
        monkeypatch.setenv("ENGRAM_RUNS_PG_DSN", pg_dsn)
        monkeypatch.delenv("ENGRAM_GATEWAY_DB", raising=False)

        logs_root = tmp_path / "pg_logs"
        headers = {"Authorization": "Bearer pg-restart-tok"}
        crashed_run_id = f"run-pg-crashed-{uuid.uuid4().hex[:8]}"
        created_sid: str | None = None
        created_run_id: str | None = None

        async def _run_pg_e2e():
            nonlocal created_sid, created_run_id
            # --- 进程 1 ---
            app1 = create_app(
                runtime_factory=lambda: _build_stub_runtime(logs_root, reply_text="pg-persisted"),
                auth_token="pg-restart-tok",
            )
            async with app1.router.lifespan_context(app1):
                assert isinstance(app1.state.session_registry._store, PGSessionStore)
                transport1 = httpx.ASGITransport(app=app1)
                async with httpx.AsyncClient(
                    transport=transport1, base_url="http://testserver", headers=headers
                ) as c1:
                    sess = (await c1.post("/sessions", json={"user_id": "pg-alice"})).json()
                    created_sid = sess["session_id"]
                    tid = sess["thread_id"]

                    async with c1.stream(
                        "POST",
                        f"/sessions/{created_sid}/research",
                        json={"message": "pg remember"},
                    ) as r:
                        assert r.status_code == 200
                        created_run_id = r.headers["X-Run-Id"]
                        await r.aread()

                    app1.state.run_store.upsert({
                        "run_id": crashed_run_id,
                        "thread_id": tid,
                        "user_id": "pg-alice",
                        "status": "running",
                        "created_at": "2026-12-04T10:00:00+08:00",
                        "updated_at": "2026-12-04T10:00:01+08:00",
                        "started_at": "2026-12-04T10:00:01+08:00",
                    })

            # --- 进程 2（模拟重启） ---
            reset_checkpointer()
            app2 = create_app(
                runtime_factory=lambda: _build_stub_runtime(logs_root, reply_text="pg-after"),
                auth_token="pg-restart-tok",
            )
            async with app2.router.lifespan_context(app2):
                assert isinstance(app2.state.session_registry._store, PGSessionStore)
                transport2 = httpx.ASGITransport(app=app2)
                async with httpx.AsyncClient(
                    transport=transport2, base_url="http://testserver", headers=headers
                ) as c2:
                    sessions = (await c2.get("/sessions")).json()
                    assert any(s["session_id"] == created_sid for s in sessions)

                    msgs = (await c2.get(f"/sessions/{created_sid}/messages")).json()
                    contents = [m["content"] for m in msgs]
                    assert any("pg remember" in c for c in contents)
                    assert any("pg-persisted" in c for c in contents)

                    runs = {
                        item["run_id"]: item
                        for item in (await c2.get(f"/sessions/{created_sid}/runs")).json()
                    }
                    assert runs[created_run_id]["status"] == "success"
                    assert runs[crashed_run_id]["status"] == "error"
                    assert runs[crashed_run_id]["error"] == "gateway_restarted"

                    # 清理测试产生的 session
                    assert (await c2.delete(f"/sessions/{created_sid}")).status_code == 204

            # 清理测试产生的 runs 记录
            import psycopg

            with psycopg.connect(pg_dsn, autocommit=True) as conn:
                conn.execute(
                    "DELETE FROM runs WHERE run_id = ANY(%s)",
                    ([r for r in (created_run_id, crashed_run_id) if r],),
                )

        asyncio.run(_run_pg_e2e())
