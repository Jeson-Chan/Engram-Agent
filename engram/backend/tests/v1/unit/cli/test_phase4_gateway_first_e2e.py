"""Phase 4B/4C 端到端集成测试：TUI 与交互式 CLI 经由真实 FastAPI Gateway 运行，无进程内直连。"""

from __future__ import annotations

import ast
import asyncio
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage
from rich.console import Console

from engram.backend.agents.mcp.guards.credential_sanitizer import CredentialSanitizer
from engram.backend.agents.middlewares.steer_queue import get_steer_queues
from engram.backend.app.cli import main as cli_main
from engram.backend.app.client.gateway_client import AsyncGatewayClient, GatewayClient
from engram.backend.app.gateway.main import create_app
from engram.backend.app.tui.app import EngramTUI
from engram.backend.app.tui.cockpit import GatewayClient as CockpitGatewayClient
from engram.backend.app.tui.conversation import ConversationLog


@dataclass
class _FakeReportResult:
    final_report: str


@dataclass
class _FakeArtifact:
    path: str


class _FakeRunManager:
    def __init__(self, tmp_path: Path) -> None:
        self._base = tmp_path / "runs"
        self._counter = 0

    def create_run(
        self,
        *,
        thread_id: str,
        user_id: str,
        run_id: str | None = None,
        session_id: str | None = None,
        model_name: str | None = None,
    ) -> Any:
        self._counter += 1
        rid = run_id or f"run-p4-{self._counter}"
        out = self._base / rid
        out.mkdir(parents=True, exist_ok=True)
        ev_path = out / "events.jsonl"
        ev_path.write_text("", encoding="utf-8")
        return SimpleNamespace(
            run_id=rid,
            thread_id=thread_id,
            user_id=user_id,
            output_dir=out,
            events_path=ev_path,
            journal=None,
            config=SimpleNamespace(
                runtime=SimpleNamespace(
                    expert_mode=False,
                    max_loop_steps=10,
                    graph_node_multiplier=4,
                    plan_enabled=False,
                    timezone="UTC",
                )
            ),
        )

    def mark_running(self, run_id: str) -> None:
        return None

    def mark_success(self, run_id: str, **kwargs: Any) -> None:
        return None

    def mark_failed(self, run_id: str, reason: str = "") -> None:
        return None

    def mark_cancelled(self, run_id: str, reason: str = "") -> None:
        return None


class _FakeGraph:
    def __init__(self) -> None:
        self.captured_configs: list[dict[str, Any]] = []
        self.messages_by_thread: dict[str, list[Any]] = {}

    async def astream(self, inputs: dict[str, Any], config: dict[str, Any], **kwargs: Any):
        self.captured_configs.append(dict(config))
        tid = config["configurable"]["thread_id"]
        msgs = self.messages_by_thread.setdefault(tid, [])
        user_msg = inputs["messages"][0]
        user_text = user_msg.content if hasattr(user_msg, "content") else str(user_msg)
        msgs.append(HumanMessage(content=user_text))
        reply = f"Gateway reply to: {user_text}"
        msgs.append(AIMessage(content=reply))
        yield ("messages", (AIMessage(content=reply), {"langgraph_node": "agent"}))

    async def aget_state(self, config: dict[str, Any]) -> Any:
        tid = config["configurable"]["thread_id"]
        return SimpleNamespace(values={"messages": list(self.messages_by_thread.get(tid, []))})


class _FakeGatewayRuntime:
    def __init__(self, tmp_path: Path) -> None:
        self.thread_id = "rt-default"
        self.thread_dir = tmp_path / "threads" / "rt-default"
        self.researcher_model_name = "deepseek-chat"
        self.startup_warnings = ()
        self.run_manager = _FakeRunManager(tmp_path)
        self.graph = _FakeGraph()
        self.leader_agent = SimpleNamespace(
            graph=self.graph,
            tools=[SimpleNamespace(name="web_search", description="Search web")],
        )
        self.config = SimpleNamespace(
            runtime=SimpleNamespace(
                expert_mode=False,
                logs_root=str(tmp_path / "logs"),
                max_loop_steps=10,
                graph_node_multiplier=4,
                plan_enabled=False,
                timezone="UTC",
            ),
            reporting=SimpleNamespace(save_artifact=True),
            sandbox=SimpleNamespace(use="local", timeout=60),
        )
        self._sanitizer = CredentialSanitizer()
        self.mcp_manager = SimpleNamespace(
            _loader=SimpleNamespace(sanitizer=self._sanitizer),
            list_servers=lambda: [
                {"name": "docs", "transport": "http", "tool_count": 2, "health_state": "healthy"}
            ],
            refresh=self._async_noop,
        )
        self.skill_manager = SimpleNamespace(
            list_skills=lambda: [{"name": "deep-research", "description": "Deep synthesis"}],
            store=SimpleNamespace(list_active=lambda: [], get_active=lambda name: None),
        )
        self._artifact_dir = tmp_path / "artifacts"
        self.capability_registry = SimpleNamespace(
            get_model=lambda role: SimpleNamespace(model_name="deepseek-chat", max_tokens=64000),
            get_reporter=lambda: SimpleNamespace(
                generate_report=lambda state, run_context=None, **kw: _FakeReportResult(
                    final_report=f"# Synthesized Report\n\nTopic: {state.get('research_question', 'auto')}"
                )
            ),
            get_artifact_store=lambda: SimpleNamespace(
                save_artifact=lambda **kw: self._save_artifact(**kw)
            ),
        )
        self.reload_calls = 0

    async def _async_noop(self) -> None:
        return None

    def _save_artifact(self, *, content: str, output_dir: Path, filename: str, **kwargs: Any) -> _FakeArtifact:
        out = Path(output_dir) / filename
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(content, encoding="utf-8")
        return _FakeArtifact(path=str(out))

    def reload_mcp_tools(self) -> _FakeGatewayRuntime:
        self.reload_calls += 1
        return self


def test_tui_end_to_end_over_real_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """EngramTUI 端到端走真实 Gateway：/status → /rounds → SSE 对话 → Steer → /report → 历史回放。"""
    monkeypatch.setenv("ENGRAM_GATEWAY_DB", "memory")
    monkeypatch.delenv("ENGRAM_PG_DSN", raising=False)
    monkeypatch.delenv("ENGRAM_RUNS_PG_DSN", raising=False)

    rt = _FakeGatewayRuntime(tmp_path)
    app_asgi = create_app(runtime_factory=lambda: rt, bind_host="127.0.0.1", auth_token="p4-tok")

    with TestClient(app_asgi) as sync_tc:
        core_sync = GatewayClient("http://testserver", token="p4-tok", client=sync_tc)
        cockpit_gw = CockpitGatewayClient(
            base_url="http://testserver", token="p4-tok", core_client=core_sync
        )

        async def _run() -> None:
            transport = httpx.ASGITransport(app=app_asgi)
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://testserver",
                headers={"Authorization": "Bearer p4-tok"},
            ) as raw_async:
                async_gw = AsyncGatewayClient(
                    "http://testserver", token="p4-tok", client=raw_async
                )
                tui = EngramTUI(
                    gateway_url="http://testserver",
                    gateway_token="p4-tok",
                    gateway_client=cockpit_gw,
                    async_gateway_client=async_gw,
                )
                async with tui.run_test(size=(120, 40)) as pilot:
                    await pilot.pause(0.15)
                    assert tui.cli_state["model"] == "deepseek-chat"
                    assert tui.cli_state["default_max_loop_steps"] == 10

                    tui._enter_conversation_mode()
                    tui._handle_command("/rounds 5")
                    tui._handle_command("/effort high")
                    assert tui.cli_state["max_loop_steps"] == 5
                    assert tui.cli_state["reasoning_effort"] == "high"

                    worker = tui._run_research("hello gateway")
                    await worker.wait()
                    await pilot.pause(0.1)

                    assert tui._gateway_session_id is not None
                    assert rt.graph.captured_configs
                    last_full_cfg = rt.graph.captured_configs[-1]
                    last_cfg = last_full_cfg["configurable"]
                    assert last_full_cfg["recursion_limit"] == 5 * 4
                    assert last_cfg["reasoning_effort"] == "high"

                    conv = tui.query_one(ConversationLog)
                    rendered = "\n".join(line.text for line in conv.lines)
                    assert "Gateway reply to: hello gateway" in rendered

                    # Steer goes through POST /sessions/{id}/steer onto session thread_id
                    get_steer_queues().drain(tui.active_thread_id)
                    tui._queue_steer("focus on benchmarks")
                    await pilot.pause(0.15)
                    assert get_steer_queues().drain(tui.active_thread_id) == ["focus on benchmarks"]

                    # Manual /report goes through POST /sessions/{id}/report
                    rep_worker = tui._trigger_report("Phase 4 E2E")
                    await rep_worker.wait()
                    await pilot.pause(0.1)
                    rendered_after_rep = "\n".join(line.text for line in conv.lines)
                    assert "Report generated" in rendered_after_rep

                    # Reloading history uses GET /sessions/{id}/messages
                    hist_worker = tui._load_thread_history()
                    await hist_worker.wait()
                    await pilot.pause(0.1)
                    rendered_hist = "\n".join(line.text for line in conv.lines)
                    assert "Gateway reply to: hello gateway" in rendered_hist

        asyncio.run(_run())


def test_cli_interactive_end_to_end_over_real_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`engram cli` 交互主循环经由真实 Gateway 完成 /tools、/mcp reload、对话流与 /report。"""
    monkeypatch.setenv("ENGRAM_GATEWAY_DB", "memory")
    monkeypatch.delenv("ENGRAM_PG_DSN", raising=False)
    monkeypatch.delenv("ENGRAM_RUNS_PG_DSN", raising=False)

    rt = _FakeGatewayRuntime(tmp_path)
    app_asgi = create_app(runtime_factory=lambda: rt, bind_host="127.0.0.1", auth_token="cli-tok")

    scripted_inputs = iter([
        "/tools",
        "/mcp reload",
        "hello interactive cli",
        "/report CLI Summary",
        "/exit",
    ])

    async def _fake_input() -> str:
        return next(scripted_inputs)

    buf = StringIO()
    con = Console(file=buf, force_terminal=False, width=120)

    with TestClient(app_asgi) as sync_tc:
        transport = httpx.ASGITransport(app=app_asgi)

        async def _run() -> int:
            raw_async = httpx.AsyncClient(
                transport=transport,
                base_url="http://testserver",
                headers={"Authorization": "Bearer cli-tok"},
            )
            return await cli_main._run_chat_async(
                gateway_url="http://testserver",
                gateway_token="cli-tok",
                provider=None,
                model=None,
                is_remote=False,
                client_factory=lambda url, token=None: GatewayClient(
                    url, token=token, client=sync_tc
                ),
                async_client_factory=lambda url, token=None: AsyncGatewayClient(
                    url, token=token, client=raw_async
                ),
                input_fn=_fake_input,
                console=con,
            )

        rc = asyncio.run(_run())

    assert rc == 0
    out = buf.getvalue()
    assert "web_search" in out
    assert "MCP tools reloaded" in out
    assert rt.reload_calls == 1
    assert "Gateway reply to: hello interactive cli" in out
    assert "Synthesized Report" in out


def test_remote_gateway_url_skips_local_env_wizard(monkeypatch: pytest.MonkeyPatch) -> None:
    """远端 `--gateway-url` 模式下 `engram` 与 `engram cli` 均跳过本机 .env 向导。"""
    wizard_called = False
    chat_calls: list[dict[str, Any]] = []

    def _fail_wizard(_root: Path) -> bool:
        nonlocal wizard_called
        wizard_called = True
        return False

    def _fake_run_chat(**kwargs: Any) -> int:
        chat_calls.append(kwargs)
        return 0

    monkeypatch.setattr("engram.backend.app.cli.setup_wizard.ensure_config", _fail_wizard)
    monkeypatch.setattr(cli_main, "run_chat", _fake_run_chat)

    rc_tui = cli_main.main(["--gateway-url", "https://gw.example.com"])
    rc_cli = cli_main.main(["cli", "--gateway-url", "https://gw.example.com"])
    assert rc_tui == 0
    assert rc_cli == 0
    assert wizard_called is False
    assert chat_calls[0]["is_remote"] is True and chat_calls[0]["legacy"] is False
    assert chat_calls[1]["is_remote"] is True and chat_calls[1]["legacy"] is True


def test_clients_have_zero_in_process_bootstrap_or_stream_service_imports() -> None:
    """架构硬约束：TUI 与 CLI 客户端入口禁止直接导入 bootstrap 或 EngramStreamClient。"""
    forbidden_modules = {
        "engram.backend.app.bootstrap",
        "engram.backend.app.services.stream_service",
    }
    root = Path(__file__).resolve().parents[6]
    checked_files = [
        root / "engram/backend/app/tui/app.py",
        root / "engram/backend/app/tui/cockpit.py",
        root / "engram/backend/app/tui/mcp_panel.py",
        root / "engram/backend/app/cli/main.py",
        root / "engram/backend/app/cli/commands.py",
    ]
    for path in checked_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert node.module not in forbidden_modules, (
                    f"{path} must not import {node.module}"
                )
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name not in forbidden_modules, (
                        f"{path} must not import {alias.name}"
                    )
