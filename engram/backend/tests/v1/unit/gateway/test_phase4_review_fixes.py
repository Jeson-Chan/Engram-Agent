"""Phase 4 双轴审查修复阻断性回归测试（安全、并发、路径边界、客户端与面板隔离）。"""

from __future__ import annotations

import asyncio
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from rich.console import Console

from engram.backend.agents.mcp.guards.credential_sanitizer import CredentialSanitizer
from engram.backend.app.cli import main as cli_main
from engram.backend.app.cli.commands import handle_command
from engram.backend.app.cli.stream_handler import StreamRenderer
from engram.backend.app.client.gateway_client import (
    GatewayClient,
    GatewayRunError,
    SSEFrame,
)
from engram.backend.app.gateway.main import create_app
from engram.backend.app.gateway.views import runtime_status_from_runtime
from engram.backend.app.tui.app import EngramTUI
from engram.backend.app.tui.cockpit import (
    GatewayClient as CockpitGatewayClient,
    InspectorPanel,
    MemoryPanel,
)


def test_mcp_reload_passes_refresh_false_and_delete_sanitizes_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Standards High 1 & Spec Low 2: _reload_runtime_mcp 传 refresh=False，DELETE 异常脱敏。"""
    monkeypatch.setenv("ENGRAM_GATEWAY_DB", "memory")
    monkeypatch.delenv("ENGRAM_PG_DSN", raising=False)
    monkeypatch.delenv("ENGRAM_RUNS_PG_DSN", raising=False)

    reload_refresh_args: list[bool] = []
    sanitizer = CredentialSanitizer()
    secret = "TopSecretDeleteToken8899"
    sanitizer.register_secrets([secret])

    class _Mgr:
        def __init__(self) -> None:
            self._loader = SimpleNamespace(sanitizer=sanitizer)
            self.refresh_calls = 0

        def list_servers(self) -> list[dict[str, Any]]:
            return []

        async def add_server(self, cfg: Any) -> bool:
            return True

        async def refresh(self) -> None:
            self.refresh_calls += 1

        async def remove_server(self, name: str) -> bool:
            if name == "boom":
                raise RuntimeError(f"failed closing server with token={secret}")
            return True

    class _Rt:
        def __init__(self) -> None:
            self.mcp_manager = _Mgr()

        def reload_mcp_tools(self, *, refresh: bool = True) -> _Rt:
            reload_refresh_args.append(refresh)
            return self

    rt = _Rt()
    app = create_app(runtime_factory=lambda: rt, bind_host="127.0.0.1", auth_token="tok")
    headers = {"Authorization": "Bearer tok"}
    with TestClient(app) as tc:
        r_add = tc.post(
            "/mcp/servers",
            json={"name": "s1", "transport": "http", "url": "https://example.com/mcp"},
            headers=headers,
        )
        assert r_add.status_code == 200
        r_rel = tc.post("/mcp/reload", headers=headers)
        assert r_rel.status_code == 200
        assert reload_refresh_args == [False, False]
        assert rt.mcp_manager.refresh_calls == 1

        r_del_err = tc.delete("/mcp/servers/boom", headers=headers)
        assert r_del_err.status_code == 503
        assert secret not in r_del_err.text


def test_session_thread_id_and_report_path_traversal_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Standards High 2: 拒绝非法 thread_id 路径穿越，保护 report 落盘边界。"""
    monkeypatch.setenv("ENGRAM_GATEWAY_DB", "memory")
    monkeypatch.delenv("ENGRAM_PG_DSN", raising=False)
    monkeypatch.delenv("ENGRAM_RUNS_PG_DSN", raising=False)

    rt = SimpleNamespace(
        thread_id="safe-default",
        config=SimpleNamespace(
            runtime=SimpleNamespace(logs_root=str(tmp_path / "logs")),
            reporting=SimpleNamespace(save_artifact=True),
        ),
    )
    app = create_app(runtime_factory=lambda: rt, bind_host="127.0.0.1", auth_token="tok")
    headers = {"Authorization": "Bearer tok"}
    with TestClient(app) as tc:
        for bad_tid in ("../../escaped", "/tmp/escaped", "a/b", "a\\b"):
            r = tc.post("/sessions", json={"thread_id": bad_tid}, headers=headers)
            assert r.status_code == 422, f"expected 422 for {bad_tid!r}, got {r.status_code}"

        # Defense-in-depth: even if a legacy session record has a bad thread_id, /report blocks it
        rec = app.state.session_registry.create(user_id="u1", thread_id="legit-id")
        rec.thread_id = "../../escaped"
        r_rep = tc.post(f"/sessions/{rec.session_id}/report", json={}, headers=headers)
        assert r_rep.status_code == 400
        assert r_rep.json()["code"] == "invalid_request"


def test_status_redacts_startup_warning_dsn_secrets() -> None:
    """Standards High 3: GET /status startup_warnings 必须脱敏 PG/Redis DSN 密码。"""
    rt = SimpleNamespace(
        researcher_model_name="deepseek-chat",
        startup_warnings=(
            "Postgres unreachable: postgresql://engram:SuperSecretPgPass123@db.internal:5432/engram",
            "Redis failed: redis://:SuperSecretRedis99@cache.internal:6379/0",
        ),
    )
    dump = runtime_status_from_runtime(rt).model_dump_json()
    assert "SuperSecretPgPass123" not in dump
    assert "SuperSecretRedis99" not in dump
    assert "[REDACTED]" in dump


def test_gateway_client_escapes_path_segments_against_traversal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Standards High 4: URL 路径段百分号转义，防止 ../ 越权访问其他路由。"""
    monkeypatch.setenv("ENGRAM_GATEWAY_DB", "memory")
    monkeypatch.delenv("ENGRAM_PG_DSN", raising=False)
    monkeypatch.delenv("ENGRAM_RUNS_PG_DSN", raising=False)

    rt = SimpleNamespace(mcp_manager=SimpleNamespace(list_servers=lambda: []))
    app = create_app(runtime_factory=lambda: rt, bind_host="127.0.0.1", auth_token="tok")

    with TestClient(app) as tc:
        gw = GatewayClient("http://testserver", token="tok", client=tc)
        sess = gw.create_session(thread_id="safe-thread-1")
        sid = sess["session_id"]

        # Must NOT delete the session via path traversal
        with pytest.raises(GatewayRunError):
            gw.remove_mcp_server(f"../../sessions/{sid}")

        # Session must still exist
        listed = gw.list_sessions()
        assert any(s["session_id"] == sid for s in listed)

        # Must NOT traverse to /status
        with pytest.raises(GatewayRunError):
            gw.get_skill_info("../../status")


def test_tui_memory_panel_uses_user_id_and_inspector_uses_gateway_capabilities() -> None:
    """Standards High 5 & Spec Medium 4: MemoryPanel 透传 user_id；InspectorPanel 走 /capabilities 与 /status。"""

    class _StubGw:
        base = "https://remote.example.com"
        last_error = None
        last_error_kind = None

        def status(self) -> dict[str, Any]:
            return {
                "model": "deepseek-chat",
                "provider": "deepseek",
                "mode": "lightweight",
                "skills": [],
                "mcp": [],
                "models": [],
                "tools": [],
                "startup_warnings": [],
                "context_window": 64000,
                "mcp_tool_count": 0,
                "default_max_loop_steps": 12,
                "reasoning_effort_supported": False,
            }

        def capabilities(self) -> dict[str, Any]:
            return {
                "deployment": "docker",
                "capabilities": [
                    {"label": "LLM", "state": "on", "detail": "remote ok"},
                ],
            }

        def memory_stats(self, user_id: str | None = None) -> dict[str, Any]:
            return {"total": 0, "hot": 0, "cold": 0, "forgotten": 0, "consolidation": 0}

        def memory_traces(self, user_id: str | None = None, q: str | None = None) -> list[dict]:
            return []

    async def _check() -> None:
        tui = EngramTUI(
            user_id="alice",
            gateway_client=_StubGw(),
            is_remote_gateway=True,
        )
        async with tui.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.15)
            tui.action_memory_panel()
            await pilot.pause()
            assert isinstance(tui.screen, MemoryPanel)
            assert tui.screen._user_id == "alice"
            await pilot.press("escape")
            await pilot.pause()

            tui.action_inspector()
            await pilot.pause(0.2)
            assert isinstance(tui.screen, InspectorPanel)
            text = tui.screen.rendered_text
            assert "当前 provider 不支持" in text
            assert "docker 容器" in text

    asyncio.run(_check())


def test_cockpit_client_distinguishes_401_and_503_from_offline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Standards Medium 5: cockpit.GatewayClient 区分 401/503 与真离线。"""
    monkeypatch.setenv("ENGRAM_GATEWAY_DB", "memory")
    monkeypatch.delenv("ENGRAM_PG_DSN", raising=False)
    monkeypatch.delenv("ENGRAM_RUNS_PG_DSN", raising=False)
    monkeypatch.setenv("ENGRAM_MEMORY_USE", "")

    rt = SimpleNamespace()
    app = create_app(runtime_factory=lambda: rt, bind_host="127.0.0.1", auth_token="good-tok")
    with TestClient(app) as tc:
        bad_core = GatewayClient("http://testserver", token="wrong-tok", client=tc)
        bad_cockpit = CockpitGatewayClient(base_url="http://testserver", core_client=bad_core)
        assert bad_cockpit.memory_stats() is None
        assert bad_cockpit.last_error_kind == "auth"
        assert "鉴权失败" in bad_cockpit.error_hint()

        good_core = GatewayClient("http://testserver", token="good-tok", client=tc)
        good_cockpit = CockpitGatewayClient(base_url="http://testserver", core_client=good_core)
        assert good_cockpit.memory_stats() is None
        assert good_cockpit.last_error_kind == "service_unavailable"
        assert "503" in good_cockpit.error_hint()


@pytest.mark.asyncio
async def test_skill_api_lock_reason_and_503_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    """Standards Medium 4 & Spec Medium 1: 并发初始化串行、rejected 含脱敏 reason、存储错误返 503。"""
    monkeypatch.setenv("ENGRAM_GATEWAY_DB", "memory")
    monkeypatch.delenv("ENGRAM_PG_DSN", raising=False)
    monkeypatch.delenv("ENGRAM_RUNS_PG_DSN", raising=False)

    init_count = 0

    class _Evo:
        def run_cycle(self) -> list[Any]:
            return [
                SimpleNamespace(
                    skill_name="demo",
                    evolution_type="FIX",
                    eval_score=0.5,
                    gate_decision="accept",
                    created_version_id=None,
                )
            ]

    class _Mgr:
        def __init__(self) -> None:
            self._evo = None
            self.store = SimpleNamespace(
                list_active=lambda: (_ for _ in ()).throw(OSError("sqlite locked")),
            )

        def get_evolution_manager(self) -> Any:
            return self._evo

        def ensure_evolution_manager(self, *, llm: Any, journal: Any) -> Any:
            nonlocal init_count
            import time

            time.sleep(0.05)
            init_count += 1
            self._evo = _Evo()
            return self._evo

    rt = SimpleNamespace(
        skill_manager=_Mgr(),
        capability_registry=SimpleNamespace(get_model=lambda _role: object()),
        thread_journal=None,
    )
    app = create_app(runtime_factory=lambda: rt, bind_host="127.0.0.1", auth_token="tok")

    with TestClient(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"Authorization": "Bearer tok"},
        ) as client:
            r1, r2 = await asyncio.gather(
                client.post("/skills/evolve", json={"mode": "cycle"}),
                client.post("/skills/evolve", json={"mode": "cycle"}),
            )
            assert r1.status_code == 200 and r2.status_code == 200
            assert init_count == 1
            rec = r1.json()["records"][0]
            assert rec["accepted"] is False
            assert rec["reason"]

            r_503 = await client.get("/skills/info")
            assert r_503.status_code == 503
            assert r_503.json()["code"] == "service_unavailable"


def test_commands_handle_gateway_errors_and_never_activate_unverified_skill() -> None:
    """Standards Medium 1 & 2: CLI 命令捕获 GatewayClientError，离线/未启用时不静默激活 skill。"""
    unreachable = GatewayClient("http://127.0.0.1:1", timeout=0.2)
    for cmd in ("/skill list", "/skill info", "/skill bogus", "/mcp list"):
        buf = StringIO()
        state: dict[str, Any] = {}
        rc = handle_command(cmd, Console(file=buf, force_terminal=False), None, state, unreachable)
        assert rc is False
        assert state.get("skill_override") is None
        assert buf.getvalue().strip()

    disabled_gw = SimpleNamespace(list_skills=lambda q=None: {"enabled": False, "skills": []})
    buf2 = StringIO()
    state2: dict[str, Any] = {}
    handle_command("/skill bogus", Console(file=buf2, force_terminal=False), None, state2, disabled_gw)
    assert state2.get("skill_override") is None
    assert "not enabled" in buf2.getvalue().lower()


def test_gateway_url_before_subcommand_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    """Spec Medium 3: `engram --gateway-url <url> cli|run` 不被子解析器 default=None 覆盖。"""
    wizard_called = False
    seen_chat: list[dict[str, Any]] = []
    seen_run: list[Any] = []

    monkeypatch.setattr(
        "engram.backend.app.cli.setup_wizard.ensure_config",
        lambda _root: (_ for _ in ()).throw(AssertionError("local wizard must not run for remote URL")),
    )
    monkeypatch.setattr(cli_main, "run_chat", lambda **kw: seen_chat.append(kw) or 0)
    monkeypatch.setattr(cli_main, "_run_via_gateway", lambda args: seen_run.append(args) or 0)

    assert cli_main.main(["--gateway-url", "https://gw.example.com", "cli"]) == 0
    assert seen_chat[-1]["gateway_url"] == "https://gw.example.com"
    assert seen_chat[-1]["is_remote"] is True

    assert cli_main.main(["--gateway-url", "https://gw.example.com", "run", "hello"]) == 0
    assert seen_run[-1].gateway_url == "https://gw.example.com"
    assert wizard_called is False


def test_cli_buffer_truncated_fetches_snapshot_and_renders_steer_sandbox() -> None:
    """Spec Medium 2: CLI 渲染 steer_injected/sandbox_update，且 buffer_truncated 回查 runs+messages。"""
    buf = StringIO()
    con = Console(file=buf, force_terminal=False, width=120)
    cli_state: dict[str, Any] = {}
    renderer = StreamRenderer(console=con, cli_state=cli_state)
    renderer.render({"type": "steer_injected", "content": "focus 2026", "tool_name": None, "tool_args": None, "tool_result": None, "msg_id": None})
    renderer.render({"type": "sandbox_update", "content": "sb-42", "tool_name": None, "tool_args": None, "tool_result": None, "msg_id": None})
    assert "Steer injected" in buf.getvalue()
    assert cli_state["sandbox_id"] == "sb-42"

    class _TruncAsyncGw:
        def __init__(self, url: str, token: str | None = None) -> None:
            self.queried_runs = False
            self.queried_msgs = False

        async def status(self) -> dict[str, Any]:
            return {"model": "m1", "mode": "lightweight", "tools": [], "skills": [], "models": []}

        async def create_session(self, **kw: Any) -> dict[str, Any]:
            return {"session_id": "s1", "thread_id": "t1"}

        async def stream_execution(self, *args: Any, **kw: Any):
            yield SSEFrame(event="buffer_truncated", data={"run_id": "r-trunc"})

        async def get_runs(self, sid: str) -> list[dict[str, Any]]:
            self.queried_runs = True
            return [{"run_id": "r-trunc", "status": "success"}]

        async def get_messages(self, sid: str) -> list[dict[str, Any]]:
            self.queried_msgs = True
            return [{"role": "assistant", "content": "Recovered snapshot answer"}]

        async def aclose(self) -> None:
            return None

    created_async: list[_TruncAsyncGw] = []
    inputs = iter(["ask something", "/exit"])

    async def _inp() -> str:
        return next(inputs)

    out_buf = StringIO()
    rc = asyncio.run(
        cli_main._run_chat_async(
            gateway_url="http://testserver",
            gateway_token="tok",
            provider=None,
            model=None,
            client_factory=lambda u, token=None: SimpleNamespace(close=lambda: None),
            async_client_factory=lambda u, token=None: (
                created_async.append(_TruncAsyncGw(u, token)) or created_async[-1]
            ),
            input_fn=_inp,
            console=Console(file=out_buf, force_terminal=False, width=120),
        )
    )
    assert rc == 0
    assert created_async[0].queried_runs is True
    assert created_async[0].queried_msgs is True
    assert "Recovered snapshot answer" in out_buf.getvalue()
