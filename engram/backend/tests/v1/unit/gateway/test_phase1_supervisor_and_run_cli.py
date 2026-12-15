"""Phase 1 GatewaySupervisor 生命周期专项测试 & `engram run` 脚本兼容测试（Task 4.2）。

覆盖：
1. GatewaySupervisor 并发拉起：仅启动一个网关进程，多客户端共享同一 instance_id / token；
   首个客户端退出不关闭，租约归零时发送 /internal/shutdown 优雅回收并清理状态文件。
2. 端口被非 Engram HTTP 服务占用 → 快速抛出 GatewayPortConflictError（不复用也不关闭）。
3. 子进程早退 → 抛出 GatewayStartError 且透出诊断日志。
4. PID 复用防护：陈旧/篡改的 process_create_time 状态文件被自动清理，不误用。
5. `engram run` 脚本契约：退出码 0/1/2/130、stdout/stderr 分离、--no-artifact、
   请求级参数隔离不修改网关全局配置、远程/容器路径不可见时自动下载 events.jsonl 与报告落盘。
"""

from __future__ import annotations

import http.server
import json
import socket
import socketserver
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, TypedDict

import httpx
import pytest
from langchain_core.messages import AIMessage, BaseMessage
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages

from engram.backend.agents.config.loader import load_config
from engram.backend.agents.runtime.checkpointer import get_checkpointer, reset_checkpointer
from engram.backend.agents.runtime.run_manager import RunManager
from engram.backend.app.cli.main import _run_via_gateway
from engram.backend.app.client.gateway_client import (
    GatewayRunError,
)
from engram.backend.app.client.gateway_supervisor import (
    GatewayConnectionInfo,
    GatewayPortConflictError,
    GatewayStartError,
    GatewaySupervisor,
    _atomic_write_restricted_json,
    _get_process_create_time,
)
from engram.backend.app.gateway.main import create_app


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _write_fake_gateway_script(script_path: Path) -> Path:
    """写一个极速启动的真实 FastAPI + uvicorn 网关子进程脚本（支持 auth /health /sessions /internal/shutdown）。"""
    script_path.write_text(
        """
import os, sys, asyncio
import uvicorn
from langgraph.checkpoint.memory import InMemorySaver
from engram.backend.agents.runtime.run_store import InMemoryRunStore
from engram.backend.app.gateway.main import create_app
from engram.backend.app.gateway.session_store import InMemorySessionStore

host = sys.argv[1]
port = int(sys.argv[2])
token = os.environ.get("ENGRAM_GATEWAY_AUTH_TOKEN", "")
instance_id = os.environ.get("ENGRAM_GATEWAY_INSTANCE_ID", "")

app = create_app(
    runtime_factory=lambda: object(),
    bind_host=host,
    auth_token=token or None,
    instance_id=instance_id or None,
    checkpointer_override=InMemorySaver(),
    session_store_override=InMemorySessionStore(),
    run_store_override=InMemoryRunStore(),
)
config = uvicorn.Config(app, host=host, port=port, log_level="warning")
server = uvicorn.Server(config)
app.state.shutdown_callback = lambda: setattr(server, "should_exit", True)
server.run()
""".strip(),
        encoding="utf-8",
    )
    return script_path


class TestGatewaySupervisorLifecycle:
    def test_concurrent_launch_single_process_and_lease_zero_graceful_shutdown(self, tmp_path):
        port = _free_port()
        url = f"http://127.0.0.1:{port}"
        runtime_dir = tmp_path / ".engram"
        script = _write_fake_gateway_script(tmp_path / "fake_gw.py")
        extra_env: dict[str, str] = {
            "PYTHONPATH": str(Path(__file__).resolve().parents[6]),
        }

        def _make_sup() -> GatewaySupervisor:
            return GatewaySupervisor(
                url=url,
                runtime_dir=runtime_dir,
                startup_timeout=15.0,
                shutdown_timeout=4.0,
                spawn_cmd_builder=lambda h, p: [sys.executable, str(script), h, str(p)],
                extra_env=extra_env,
            )

        sup1 = _make_sup()
        sup2 = _make_sup()

        # 两个本地客户端并发探测并请求拉起：仅拉起一个网关进程
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(sup1.ensure_running)
            f2 = pool.submit(sup2.ensure_running)
            conn1 = f1.result()
            conn2 = f2.result()

        try:
            assert conn1.managed is True and conn2.managed is True
            assert conn1.pid == conn2.pid
            assert conn1.instance_id == conn2.instance_id
            assert conn1.token == conn2.token
            assert conn1.lease_id != conn2.lease_id

            # 状态文件存在且含 2 个租约
            state = json.loads((runtime_dir / "gateway.runtime.json").read_text(encoding="utf-8"))
            assert len(state["leases"]) == 2

            # 第一个客户端退出：网关仍保持存活
            sup1.release()
            assert _get_process_create_time(conn1.pid) is not None
            state_after_1 = json.loads(
                (runtime_dir / "gateway.runtime.json").read_text(encoding="utf-8")
            )
            assert len(state_after_1["leases"]) == 1

            # 第二个客户端退出（租约归零）：优雅关闭并清理状态文件
            sup2.release()
            assert _get_process_create_time(conn1.pid) is None
            assert not (runtime_dir / "gateway.runtime.json").exists()
        finally:
            sup1.release()
            sup2.release()

    def test_port_conflict_with_non_engram_http_service_fails_fast(self, tmp_path):
        class _ForeignHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"service": "other-app"}')

            def log_message(self, format, *args):
                pass

        server = socketserver.TCPServer(("127.0.0.1", 0), _ForeignHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            sup = GatewaySupervisor(
                url=f"http://127.0.0.1:{port}",
                runtime_dir=tmp_path / ".engram",
                startup_timeout=3.0,
            )
            with pytest.raises(GatewayPortConflictError):
                sup.ensure_running()
            # 非 Engram 进程未被误杀
            with httpx.Client(trust_env=False) as c:
                assert c.get(f"http://127.0.0.1:{port}/health").json()["service"] == "other-app"
        finally:
            server.shutdown()
            server.server_close()

    def test_early_exit_surfaces_diagnostic_log(self, tmp_path):
        port = _free_port()
        bad_script = tmp_path / "crash_gw.py"
        bad_script.write_text(
            "import sys; sys.stderr.write('BOOM_FATAL_STARTUP_ERROR\\n'); sys.exit(42)\n",
            encoding="utf-8",
        )
        sup = GatewaySupervisor(
            url=f"http://127.0.0.1:{port}",
            runtime_dir=tmp_path / ".engram",
            startup_timeout=5.0,
            spawn_cmd_builder=lambda h, p: [sys.executable, str(bad_script)],
        )
        with pytest.raises(GatewayStartError) as exc_info:
            sup.ensure_running()
        assert "code=42" in str(exc_info.value)
        assert "BOOM_FATAL_STARTUP_ERROR" in str(exc_info.value)

    def test_stale_state_with_mismatched_create_time_is_cleaned(self, tmp_path):
        port = _free_port()
        runtime_dir = tmp_path / ".engram"
        runtime_dir.mkdir(parents=True, exist_ok=True)
        state_file = runtime_dir / "gateway.runtime.json"
        # 写入当前进程 PID 但伪造极旧的 create_time（模拟 PID 复用）
        state_file.write_text(
            json.dumps({
                "pid": 1,
                "process_create_time": 1.0,
                "instance_id": "stale-instance",
                "url": f"http://127.0.0.1:{port}",
                "managed": True,
                "token": "stale-token",
                "leases": [],
            }),
            encoding="utf-8",
        )
        bad_script = tmp_path / "noop.py"
        bad_script.write_text("import sys; sys.exit(7)\n", encoding="utf-8")
        sup = GatewaySupervisor(
            url=f"http://127.0.0.1:{port}",
            runtime_dir=runtime_dir,
            startup_timeout=3.0,
            spawn_cmd_builder=lambda h, p: [sys.executable, str(bad_script)],
        )
        # 校验必须拒绝陈旧状态并清理后尝试新拉起
        with pytest.raises(GatewayStartError):
            sup.ensure_running()
        assert not state_file.exists()


# ---------------------------------------------------------------------------
# `engram run` 脚本兼容与远程产物落盘测试
# ---------------------------------------------------------------------------


class _DummyState(TypedDict):
    messages: Annotated[list[BaseMessage], add_messages]


def _make_run_args(**overrides):
    base = dict(
        question="what is engram?",
        expert=True,
        thread_id="thread-cli-test",
        run_id="run-cli-001",
        logs_root=None,
        no_artifact=False,
        provider=None,
        model=None,
        gateway_url="http://127.0.0.1:8000",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


class TestEngramRunCliCompatibility:
    def test_exit_codes_and_stdout_stderr_separation(self, capsys):
        # 退出码 2：网关连接/托管错误
        class _FailSup:
            def __init__(self, **kw):
                pass

            def __enter__(self):
                raise GatewayPortConflictError("port busy")

            def __exit__(self, *a):
                pass

        rc2 = _run_via_gateway(_make_run_args(), supervisor_factory=_FailSup)
        out2, err2 = capsys.readouterr()
        assert rc2 == 2
        assert out2 == ""
        assert "port busy" in err2

        # 退出码 1：运行错误
        class _OkSup:
            def __init__(self, **kw):
                pass

            def __enter__(self):
                return GatewayConnectionInfo(url="http://127.0.0.1:8000", token="t", managed=False)

            def __exit__(self, *a):
                pass

        class _ErrClient:
            def __init__(self, *a, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def create_session(self, **kw):
                return {"session_id": "s1"}

            def run_research(self, *a, **kw):
                raise GatewayRunError("model failed")

        rc1 = _run_via_gateway(
            _make_run_args(), supervisor_factory=_OkSup, client_factory=_ErrClient
        )
        out1, err1 = capsys.readouterr()
        assert rc1 == 1
        assert out1 == ""
        assert "model failed" in err1

        # 退出码 130：用户中断且尝试发送 cancel
        cancelled_sessions: list[str] = []

        class _InterruptClient(_ErrClient):
            def run_research(self, *a, **kw):
                raise KeyboardInterrupt()

            def cancel(self, sid: str):
                cancelled_sessions.append(sid)
                return {"cancelled": True}

        rc130 = _run_via_gateway(
            _make_run_args(), supervisor_factory=_OkSup, client_factory=_InterruptClient
        )
        out130, err130 = capsys.readouterr()
        assert rc130 == 130
        assert out130 == ""
        assert "Interrupted" in err130
        assert cancelled_sessions == ["s1"]

    def test_remote_mode_downloads_events_and_report_and_isolates_request_params(
        self, tmp_path, capsys, in_memory_gateway_stores
    ):
        """端到端走真实 Gateway（模拟容器内不可见路径），验证远程落盘与全局配置零篡改。"""
        reset_checkpointer()

        server_logs = tmp_path / "server_logs"
        client_logs = tmp_path / "client_logs"
        observed_config: dict[str, object] = {}

        def _runtime_factory():
            cfg = load_config(expert_mode=False)
            cfg = replace(
                cfg,
                runtime=replace(cfg.runtime, logs_root=str(server_logs), expert_mode=False),
            )
            rm = RunManager(cfg)
            builder = StateGraph(_DummyState)

            async def node(state: _DummyState, config):
                conf = config.get("configurable", {})
                observed_config["expert_mode"] = conf.get("expert_mode")
                observed_config["model"] = conf.get("model")
                return {"messages": [AIMessage(content="# Final Report\nAll good.", id="m-1")]}

            builder.add_node("node", node)
            builder.add_edge(START, "node")
            builder.add_edge("node", END)
            graph = builder.compile(checkpointer=get_checkpointer())
            return SimpleNamespace(
                config=cfg,
                run_manager=rm,
                researcher_model_name="global-default-model",
                leader_agent=SimpleNamespace(graph=graph),
            )

        app = create_app(
            runtime_factory=_runtime_factory,
            auth_token="remote-tok",
            **in_memory_gateway_stores,
        )

        # 启动临时真实 uvicorn 端口（模拟独立网关）
        port = _free_port()
        import uvicorn

        uv_cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
        uv_server = uvicorn.Server(uv_cfg)
        server_thread = threading.Thread(target=uv_server.run, daemon=True)
        server_thread.start()

        url = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                r = httpx.get(f"{url}/health", timeout=0.5, trust_env=False)
                if r.status_code == 200 and r.json().get("ready"):
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.1)

        try:
            class _DirectSup:
                def __init__(self, **kw):
                    pass

                def __enter__(self):
                    return GatewayConnectionInfo(url=url, token="remote-tok", managed=False)

                def __exit__(self, *a):
                    pass

            # 1. 指定 --logs-root + --expert + --model，强制下载落盘到 client_logs
            args = _make_run_args(
                question="deep research",
                expert=True,
                model="custom-request-model",
                logs_root=str(client_logs),
                no_artifact=False,
                run_id="run-remote-01",
                gateway_url=url,
            )
            rc = _run_via_gateway(args, supervisor_factory=_DirectSup)
            out, err = capsys.readouterr()
            assert rc == 0
            assert err == ""
            assert "# Final Report" in out
            assert "run_id: run-remote-01" in out

            # 提取并校验本地落盘路径真实存在且内容完整
            lines = {
                line.split(": ", 1)[0]: line.split(": ", 1)[1].strip()
                for line in out.splitlines()
                if ": " in line
            }
            local_events = Path(lines["events_jsonl"])
            local_report = Path(lines["final_report_md"])
            assert local_events.is_file()
            assert local_events.parent == client_logs / "run-remote-01"
            assert "run.finished" in local_events.read_text(encoding="utf-8")
            assert local_report.is_file()
            assert "# Final Report" in local_report.read_text(encoding="utf-8")

            # 请求级参数生效，且网关全局默认未被篡改
            assert observed_config["expert_mode"] is True
            assert observed_config["model"] == "custom-request-model"
            assert app.state.runtime.config.runtime.expert_mode is False
            assert app.state.runtime.researcher_model_name == "global-default-model"

            # 2. --no-artifact 不输出 final_report_md
            args_no_art = _make_run_args(
                question="quick",
                expert=False,
                logs_root=str(client_logs),
                no_artifact=True,
                run_id="run-remote-02",
                gateway_url=url,
            )
            rc2 = _run_via_gateway(args_no_art, supervisor_factory=_DirectSup)
            out2, err2 = capsys.readouterr()
            assert rc2 == 0
            assert err2 == ""
            assert "final_report_md:" not in out2
            assert not (client_logs / "run-remote-02" / "final_report.md").exists()
        finally:
            uv_server.should_exit = True
            server_thread.join(timeout=5.0)
            reset_checkpointer()


def test_gateway_supervisor_default_startup_timeout() -> None:
    """宿主机冷启动默认超时应足够宽松（>= 30s），避免慢导入触发误超时。"""
    sup = GatewaySupervisor()
    assert sup.startup_timeout >= 30.0


def test_atomic_write_restricted_json_create_overwrite_and_unlink(tmp_path: Path) -> None:
    """受限 ACL 原子写应支持新建、同路径二次覆盖（os.replace）与删除（unlink）。"""
    target = tmp_path / "gateway.runtime.json"
    _atomic_write_restricted_json(target, {"a": 1})
    assert json.loads(target.read_text(encoding="utf-8")) == {"a": 1}

    _atomic_write_restricted_json(target, {"a": 2})
    assert json.loads(target.read_text(encoding="utf-8")) == {"a": 2}

    target.unlink()
    assert not target.exists()


def test_ensure_local_locked_terminates_spawned_process_on_state_persist_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """状态落盘失败时应回收已拉起子进程并原样抛出异常，避免孤儿进程泄漏。"""
    import engram.backend.app.client.gateway_supervisor as sup_mod

    sup = GatewaySupervisor(
        url="http://127.0.0.1:18999",
        runtime_dir=tmp_path / ".engram",
        startup_timeout=2.0,
    )
    fake_proc = SimpleNamespace(pid=43210, poll=lambda: None)
    terminated: list[int] = []
    spawned_id: dict[str, str] = {}
    probe_calls = 0

    def _fake_spawn(token: str, instance_id: str) -> SimpleNamespace:
        spawned_id["val"] = instance_id
        return fake_proc

    def _fake_probe_health(url: str, timeout: float = 1.0):
        nonlocal probe_calls
        probe_calls += 1
        # 第一次外部探测返回 down，拉起子进程后探测返回 ready=True
        if probe_calls == 1:
            return "down", None
        return "engram", {"ready": True, "instance_id": spawned_id["val"]}

    monkeypatch.setattr(sup_mod, "_is_tcp_port_open", lambda h, p: False)
    monkeypatch.setattr(sup_mod, "_probe_auth", lambda u, t, timeout=1.0: True)
    monkeypatch.setattr(sup, "_spawn_gateway", _fake_spawn)
    monkeypatch.setattr(sup_mod, "_probe_health", _fake_probe_health)
    monkeypatch.setattr(sup_mod, "_get_process_create_time", lambda pid: 1234.5)
    monkeypatch.setattr(
        sup_mod,
        "_atomic_write_restricted_json",
        lambda path, data: (_ for _ in ()).throw(PermissionError("denied")),
    )
    monkeypatch.setattr(sup_mod, "_terminate_pid", lambda pid: terminated.append(pid))

    with pytest.raises(PermissionError, match="denied"):
        sup._ensure_local_locked()

    assert terminated == [43210]
