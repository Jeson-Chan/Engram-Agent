"""Batch 2 TUI & CLI regression tests covering all 10 remediation scenarios."""

from __future__ import annotations

import asyncio
import threading
import time
from io import StringIO
from pathlib import Path
from typing import Any

from rich.color import Color
from rich.console import Console
from textual import events
from textual.app import App
from textual.containers import Container, Horizontal, VerticalScroll
from textual.geometry import Offset
from textual.selection import Selection
from textual.widgets import Input, ListView, Static

from engram.backend.app.cli.commands import handle_command
from engram.backend.app.cli.main import _run_chat_async
from engram.backend.app.client.gateway_client import (
    GatewayAuthError,
    GatewayClientError,
    GatewayConnectionError,
    GatewayRunError,
    GatewayTimeoutError,
    SSEFrame,
)
from engram.backend.app.i18n import get_locale, set_locale
from engram.backend.app.tui import app as tui_app_mod
from engram.backend.app.tui import clipboard as clipboard_mod
from engram.backend.app.tui import theme as tui_theme
from engram.backend.app.tui.app import ConversationInput, EngramTUI
from engram.backend.app.tui.cockpit import (
    GatewayClient,
    InspectorPanel,
    MemoryPanel,
    SessionSwitcher,
)
from engram.backend.app.tui.conversation import ConversationLog
from engram.backend.app.tui.mcp_panel import McpPanel
from engram.backend.app.tui.settings_screen import SettingsScreen


class _PanelHost(App):
    """Minimal host for mounting modal/screen panels under test."""

    def __init__(self, screen_factory: Any) -> None:
        super().__init__()
        self._factory = screen_factory
        self.notifications: list[str] = []

    def compose(self):
        yield Container()

    def on_mount(self) -> None:
        self.push_screen(self._factory())

    def notify(self, message: str, *args: Any, **kwargs: Any) -> None:
        self.notifications.append(str(message))
        super().notify(message, *args, **kwargs)


async def _wait_until(predicate: Any, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return bool(predicate())


# ---------------------------------------------------------------------------
# 1. GatewayClient error classification + thread-local isolation
# ---------------------------------------------------------------------------


def test_cockpit_gateway_error_classification_and_thread_isolation() -> None:
    """Classify 401/503/timeout/500/offline accurately and isolate per thread."""

    class _CoreStub:
        def __init__(self) -> None:
            self.exc: Exception | None = None

        def status(self) -> dict[str, Any]:
            if self.exc is not None:
                raise self.exc
            return {"model": "ok"}

    core: Any = _CoreStub()
    gw = GatewayClient(base_url="http://127.0.0.1:9999", core_client=core)

    cases = [
        (GatewayAuthError("HTTP 401: Unauthorized"), "auth", "401/403"),
        (GatewayClientError("HTTP 503: capability unavailable"), "service_unavailable", "503"),
        (GatewayTimeoutError("Request timed out"), "timeout", "超时"),
        (GatewayRunError("HTTP 500: internal server error"), "error", "500"),
        (GatewayConnectionError("Connection refused"), "offline", "fallback-offline"),
    ]
    for exc, expected_kind, expected_hint_sub in cases:
        core.exc = exc
        assert gw.status() is None
        assert gw.last_error_kind == expected_kind
        assert expected_hint_sub in gw.error_hint("fallback-offline")

    # Thread-local isolation: Thread A sees auth, Thread B sees timeout simultaneously
    barrier = threading.Barrier(2)
    results: dict[str, tuple[str | None, str | None]] = {}

    class _PerThreadCore:
        def status(self) -> dict[str, Any]:
            name = threading.current_thread().name
            if name == "worker-a":
                raise GatewayAuthError("HTTP 401: bad token")
            raise GatewayTimeoutError("timed out after 5s")

    per_thread_core: Any = _PerThreadCore()
    iso_gw = GatewayClient(base_url="http://127.0.0.1:9999", core_client=per_thread_core)

    def _run_thread(label: str) -> None:
        assert iso_gw.status() is None
        barrier.wait(timeout=3.0)
        results[label] = (iso_gw.last_error_kind, iso_gw.last_error)

    t1 = threading.Thread(target=_run_thread, args=("a",), name="worker-a")
    t2 = threading.Thread(target=_run_thread, args=("b",), name="worker-b")
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert results["a"][0] == "auth"
    assert results["b"][0] == "timeout"


# ---------------------------------------------------------------------------
# 2. Async slash command + single-task mutex + Steer vs `/` + Esc cancel
# ---------------------------------------------------------------------------


class _MutexSyncGateway:
    def __init__(self, release_event: threading.Event) -> None:
        self._release = release_event
        self.tools_calls = 0

    def status(self) -> dict[str, Any]:
        self.tools_calls += 1
        if self.tools_calls >= 2:
            self._release.wait(timeout=5.0)
        return {
            "model": "test-model",
            "provider": "fake",
            "mode": "lightweight",
            "context_window": 128000,
            "mcp_tool_count": 0,
            "mcp": [],
            "skills": [],
            "models": [],
            "tools": [{"name": "bash", "source": "builtin"}],
            "startup_warnings": [],
        }

    def list_skills(self, q: str | None = None) -> dict[str, Any]:
        self._release.wait(timeout=5.0)
        return {"enabled": True, "skills": [{"name": "demo", "description": "demo"}]}

    def sessions(self, user_id: str | None = None) -> list[dict[str, Any]]:
        return []


class _MutexAsyncGateway:
    def __init__(self, stream_gate: asyncio.Event) -> None:
        self._gate = stream_gate
        self.steers: list[tuple[str, str]] = []
        self.cancels: list[str] = []

    async def create_session(self, **kwargs: Any) -> dict[str, Any]:
        return {"session_id": "sess-mutex", "thread_id": "thread-mutex"}

    async def stream_execution(self, session_id: str, **kwargs: Any):
        yield SSEFrame(event="run_started", data={"run_id": "run-mutex"})
        await self._gate.wait()
        yield SSEFrame(event="done", data={"answer": "done"})

    async def steer(self, session_id: str, *, message: str) -> dict[str, Any]:
        self.steers.append((session_id, message))
        return {"queued": True}

    async def cancel(self, session_id: str) -> dict[str, Any]:
        self.cancels.append(session_id)
        return {"cancelled": True}

    async def get_messages(self, session_id: str) -> list[dict[str, Any]]:
        return []

    async def aclose(self) -> None:
        return None


def test_tui_async_command_mutex_steer_and_esc_cancel() -> None:
    """Slash commands run async without blocking UI, enforce mutex, and cancel on Esc."""

    async def check() -> None:
        release = threading.Event()
        sync_gw = _MutexSyncGateway(release)
        stream_gate = asyncio.Event()
        async_gw = _MutexAsyncGateway(stream_gate)
        app = EngramTUI(gateway_client=sync_gw, async_gateway_client=async_gw)
        exited: list[bool] = []
        orig_exit = app.exit
        setattr(app, "exit", lambda *a, **kw: exited.append(True))

        try:
            async with app.run_test(size=(110, 32)) as pilot:
                await pilot.pause(0.1)
                app._enter_conversation_mode()
                conv_inp = app.query_one("#conv-input", ConversationInput)
                conv = app.query_one(ConversationLog)

                # Start blocking async slash command (/skill list)
                await app.on_conversation_input_submitted(
                    ConversationInput.Submitted(conv_inp, "/skill list")
                )
                assert await _wait_until(lambda: app._active_task_kind == "command")
                assert app.cli_state["_running"] is True

                # Concurrent slash command & plain text rejected during command
                await app.on_conversation_input_submitted(
                    ConversationInput.Submitted(conv_inp, "/tools")
                )
                await app.on_conversation_input_submitted(
                    ConversationInput.Submitted(conv_inp, "plain text blocked")
                )
                await pilot.pause()
                rendered = "\n".join(line.text for line in conv.lines)
                assert "当前有命令执行中" in rendered
                assert not async_gw.steers

                # Esc cancels running command
                await pilot.press("escape")
                await pilot.pause()
                assert app._active_task_kind is None
                assert app.cli_state["_running"] is False
                rendered = "\n".join(line.text for line in conv.lines)
                assert "Command cancelled by user." in rendered
                release.set()

                # Start research task: plain text steers, slash commands rejected
                await app.on_conversation_input_submitted(
                    ConversationInput.Submitted(conv_inp, "investigate topic")
                )
                assert await _wait_until(
                    lambda: app._active_task_kind == "research"
                    and app._gateway_session_id == "sess-mutex"
                )

                await app.on_conversation_input_submitted(
                    ConversationInput.Submitted(conv_inp, "steer note")
                )
                await app.on_conversation_input_submitted(
                    ConversationInput.Submitted(conv_inp, "/tools")
                )
                assert await _wait_until(lambda: len(async_gw.steers) == 1)
                assert async_gw.steers == [("sess-mutex", "steer note")]
                rendered = "\n".join(line.text for line in conv.lines)
                assert "当前有研究任务运行中" in rendered

                # /exit remains allowed even while a task is active
                await app.on_conversation_input_submitted(
                    ConversationInput.Submitted(conv_inp, "/exit")
                )
                assert exited == [True]

                stream_gate.set()
                assert await _wait_until(lambda: app._active_task_kind is None)
        finally:
            release.set()
            setattr(app, "exit", orig_exit)

    asyncio.run(check())


# ---------------------------------------------------------------------------
# 3. Always-welcome startup + Ctrl+K session resume
# ---------------------------------------------------------------------------


def test_tui_startup_always_welcome_and_ctrl_k_resume() -> None:
    """Startup stays in welcome mode without resume button; Ctrl+K opens SessionSwitcher."""

    class _StatusGw:
        def __init__(self, session_list: list[dict[str, Any]]) -> None:
            self._sessions = session_list

        def status(self) -> dict[str, Any]:
            return {
                "model": "deepseek-chat",
                "provider": "deepseek",
                "mode": "lightweight",
                "context_window": 128000,
                "mcp_tool_count": 0,
                "mcp": [],
                "skills": [],
                "models": [],
                "tools": [],
                "startup_warnings": [],
            }

        def sessions(self, user_id: str | None = None) -> list[dict[str, Any]]:
            return list(self._sessions)

    class _HistoryAsyncGw:
        async def get_messages(self, session_id: str) -> list[dict[str, Any]]:
            return [
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "hello back"},
            ]

        async def aclose(self) -> None:
            return None

    async def check_with_sessions() -> None:
        prev_locale = get_locale()
        set_locale("zh")
        gw = _StatusGw([
            {
                "session_id": "sess-latest",
                "thread_id": "thread-latest",
                "user_id": "default-user",
                "metadata": {"title": "最近会话"},
            },
            {
                "session_id": "sess-older",
                "thread_id": "thread-older",
                "user_id": "default-user",
                "metadata": {"title": "较早会话"},
            },
        ])
        app = EngramTUI(gateway_client=gw, async_gateway_client=_HistoryAsyncGw())
        try:
            async with app.run_test(size=(100, 30)) as pilot:
                assert await _wait_until(lambda: app.cli_state["gateway_state"] == "online")
                assert app.has_class("welcome-mode")
                assert not app.has_class("conversation-mode")
                assert app._gateway_session_id is None
                assert app.focused is app.query_one("#welcome-input", ConversationInput)
                assert list(app.query("#welcome-resume-row")) == []
                assert list(app.query("#welcome-resume-btn")) == []

                tip_zh = str(app.query_one("#tip", Static).render())
                assert "/help 帮助" in tip_zh
                assert "Shift+拖动选取复制" in tip_zh

                set_locale("en")
                app.refresh_locale_ui()
                await pilot.pause(0.05)
                tip_en = str(app.query_one("#tip", Static).render())
                assert "/help help" in tip_en
                assert "Shift+drag to copy" in tip_en

                await pilot.press("ctrl+k")
                assert await _wait_until(lambda: isinstance(app.screen, SessionSwitcher))
                assert await _wait_until(
                    lambda: len(app.screen.query_one("#switcher-list", ListView).children) >= 2
                )
                await pilot.press("enter")
                assert await _wait_until(
                    lambda: app.has_class("conversation-mode")
                    and app._gateway_session_id == "sess-latest"
                    and app.cli_state["msg_count"] == 2
                )
                assert app.active_thread_id == "thread-latest"
                assert not app.has_class("welcome-mode")
        finally:
            set_locale(prev_locale)

    async def check_empty() -> None:
        gw = _StatusGw([])
        app = EngramTUI(gateway_client=gw, async_gateway_client=_HistoryAsyncGw())
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.1)
            assert app.cli_state["gateway_state"] == "online"
            assert app.has_class("welcome-mode")
            assert not app.has_class("conversation-mode")
            assert app._gateway_session_id is None
            assert list(app.query("#welcome-resume-row")) == []
            assert list(app.query("#welcome-resume-btn")) == []

    asyncio.run(check_with_sessions())
    asyncio.run(check_empty())


# ---------------------------------------------------------------------------
# 4. Reconnect backoff when initial /status fails and recovers
# ---------------------------------------------------------------------------


def test_tui_reconnect_backoff_recovers(monkeypatch: Any) -> None:
    """Initial /status failure enters reconnecting and recovers once gateway comes back."""
    monkeypatch.setattr(tui_app_mod, "_RECONNECT_BACKOFF_STEPS", (0.05, 0.1))

    class _FlakyGw:
        def __init__(self) -> None:
            self.calls = 0
            self.last_error_kind: str | None = None
            self.last_error: str | None = None

        def status(self) -> dict[str, Any] | None:
            self.calls += 1
            if self.calls == 1:
                self.last_error_kind = "offline"
                self.last_error = "connection refused"
                return None
            self.last_error_kind = None
            self.last_error = None
            return {
                "model": "deepseek-chat",
                "provider": "deepseek",
                "mode": "lightweight",
                "context_window": 128000,
                "mcp_tool_count": 0,
                "mcp": [],
                "skills": [],
                "models": [],
                "tools": [],
                "startup_warnings": [],
            }

        def error_hint(self, fallback: str = "") -> str:
            return fallback or "offline"

        def sessions(self, user_id: str | None = None) -> list[dict[str, Any]]:
            return []

    async def check() -> None:
        gw = _FlakyGw()
        app = EngramTUI(gateway_client=gw)
        async with app.run_test(size=(100, 30)):
            assert await _wait_until(lambda: gw.calls >= 1)
            assert await _wait_until(lambda: app.cli_state["gateway_state"] == "online")
            assert gw.calls >= 2
            assert app._reconnect_attempt == 0
            assert app._reconnect_timer is None

    asyncio.run(check())


# ---------------------------------------------------------------------------
# 5. Session switch / new resets session metrics
# ---------------------------------------------------------------------------


def test_tui_session_switch_and_new_reset_metrics() -> None:
    """Switching or creating a session resets tokens, fraction, sandbox_id, msg_count."""

    class _StubGw:
        def status(self) -> dict[str, Any]:
            return {"model": "m", "mode": "lightweight", "mcp_tool_count": 0, "mcp": []}

        def sessions(self, user_id: str | None = None) -> list[dict[str, Any]]:
            return []

        def create_session(self, **kwargs: Any) -> dict[str, Any]:
            return {"session_id": "sess-new", "thread_id": "thread-new"}

    class _EmptyAsyncGw:
        async def get_messages(self, session_id: str) -> list[dict[str, Any]]:
            return []

        async def aclose(self) -> None:
            return None

    async def check() -> None:
        app = EngramTUI(gateway_client=_StubGw(), async_gateway_client=_EmptyAsyncGw())
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.1)
            app.cli_state.update({
                "current_tokens": 4096,
                "current_fraction": 0.5,
                "sandbox_id": "sbx-123",
                "msg_count": 7,
            })
            app._on_session_picked("__new__")
            assert app.cli_state["current_tokens"] == 0
            assert app.cli_state["current_fraction"] == 0.0
            assert app.cli_state["sandbox_id"] == ""
            assert app.cli_state["msg_count"] == 0
            assert await _wait_until(lambda: app._gateway_session_id == "sess-new")

            app.cli_state.update({
                "current_tokens": 2048,
                "current_fraction": 0.25,
                "sandbox_id": "sbx-999",
                "msg_count": 4,
            })
            app._on_session_picked({
                "session_id": "sess-other",
                "thread_id": "thread-other",
                "metadata": {"title": "Other"},
            })
            assert app.cli_state["current_tokens"] == 0
            assert app.cli_state["current_fraction"] == 0.0
            assert app.cli_state["sandbox_id"] == ""
            assert app.cli_state["msg_count"] == 0

    asyncio.run(check())


# ---------------------------------------------------------------------------
# 6. InspectorPanel reflects overrides, no silent build_report fallback, r refresh
# ---------------------------------------------------------------------------


def test_inspector_panel_reflects_overrides_no_host_fallback_and_refresh(monkeypatch: Any) -> None:
    """Inspector shows /model /expert /window overrides, never calls build_report, refreshes on r."""
    monkeypatch.setattr(
        "engram.backend.app.cli.doctor.build_report",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("build_report must not be called")),
    )

    class _InspectorGw:
        def __init__(self) -> None:
            self.refresh_calls: list[bool] = []

        def status(self) -> dict[str, Any]:
            return {
                "model": "deepseek-chat",
                "provider": "deepseek",
                "mode": "lightweight",
                "skills": [],
                "mcp": [],
            }

        def capabilities(self, refresh: bool = False) -> dict[str, Any] | None:
            self.refresh_calls.append(refresh)
            if not refresh:
                return None
            return {
                "capabilities": [
                    {"name": "tavily", "state": "ready", "reason": "ok"},
                ]
            }

        def error_hint(self, fallback: str = "") -> str:
            return "网关能力暂不可用（503）：warming up"

    async def check() -> None:
        gw: Any = _InspectorGw()
        cli_state = {
            "provider": "openai",
            "model": "gpt-4o",
            "mode": "expert",
            "context_window": 64000,
            "current_tokens": 16000,
            "current_window": 128000,
            "current_fraction": 0.125,
            "max_loop_steps": 12,
            "reasoning_effort": "high",
        }
        app = _PanelHost(lambda: InspectorPanel(gw, cli_state))
        async with app.run_test(size=(100, 30)) as pilot:
            panel = app.screen
            assert isinstance(panel, InspectorPanel)
            assert await _wait_until(lambda: bool(panel.rendered_text))
            assert "openai/gpt-4o" in panel.rendered_text
            assert "会话覆盖" in panel.rendered_text
            assert "expert" in panel.rendered_text
            assert "16000 / 64000 tok（25%）" in panel.rendered_text
            assert "manual: 64000" in panel.rendered_text
            assert "能力矩阵不可用" in panel.rendered_text
            assert "503" in panel.rendered_text
            assert gw.refresh_calls == [False]

            await pilot.press("r")
            assert await _wait_until(lambda: gw.refresh_calls == [False, True])
            assert await _wait_until(lambda: "tavily" in panel.rendered_text)

    asyncio.run(check())


# ---------------------------------------------------------------------------
# 7. MemoryPanel single-tier + partial failure + clean clear/refresh
# ---------------------------------------------------------------------------


def test_memory_panel_single_tier_partial_failure_and_refresh() -> None:
    """MemoryPanel renders single-tier cleanly, handles partial traces failure, clears on refresh."""

    class _MemoryGw:
        def __init__(self) -> None:
            self.fail_traces = False

        def memory_stats(self, user_id: str) -> dict[str, Any]:
            return {
                "total": 3,
                "hot": 0,
                "cold": 0,
                "forgotten": 0,
                "consolidation": 0,
                "tiered": False,
            }

        def memory_traces(self, user_id: str, q: str | None = None) -> list[dict[str, Any]] | None:
            if self.fail_traces:
                return None
            return [{"id": "tr-1", "type": "episodic", "layer": None, "content": "single tier item"}]

        def error_hint(self, fallback: str = "") -> str:
            return "网关请求超时（timed out）"

    async def check() -> None:
        gw: Any = _MemoryGw()
        app = _PanelHost(lambda: MemoryPanel(gw, "default-user"))
        async with app.run_test(size=(100, 30)):
            panel = app.screen
            assert isinstance(panel, MemoryPanel)
            assert await _wait_until(
                lambda: bool(panel.rendered_text)
                and len(panel.query_one("#memory-list").children) == 1
                and len(panel.query_one("#memory-list").children[0].children) > 0
            )
            assert "单层存储" in panel.rendered_text
            first_label = str(panel.query_one("#memory-list").children[0].children[0].render())
            assert "[episodic] single tier item" in first_label
            assert "/None" not in first_label

            # Trigger partial failure (stats OK, traces None) + verify old list is cleared cleanly
            gw.fail_traces = True
            await panel._render_data(
                gw.memory_stats("default-user"),
                None,
                traces_error=gw.error_hint(),
            )
            items = panel.query_one("#memory-list").children
            assert len(items) == 1
            err_label = str(items[0].children[0].render())
            assert "记忆列表加载失败" in err_label
            assert "超时" in err_label

    asyncio.run(check())


# ---------------------------------------------------------------------------
# 8. McpPanel left/right cursor in Input + MCP disabled != gateway offline
# ---------------------------------------------------------------------------


def test_mcp_panel_input_cursor_and_disabled_vs_offline() -> None:
    """Left/right keys edit Input cursor; MCP disabled differs from gateway offline."""

    class _DisabledMcpGw:
        def list_mcp_servers(self) -> dict[str, Any]:
            return {"enabled": False, "servers": [], "mcp_tool_count": 0}

    async def check_disabled_and_cursor() -> None:
        app = _PanelHost(lambda: McpPanel(_DisabledMcpGw()))
        async with app.run_test(size=(100, 30)) as pilot:
            panel = app.screen
            assert isinstance(panel, McpPanel)
            assert isinstance(panel.query_one("#mcp-server-list"), VerticalScroll)
            assert await _wait_until(lambda: panel._mcp_enabled is False)
            assert panel._gateway_reachable is True

            name_inp = panel.query_one("#mcp-name", Input)
            url_inp = panel.query_one("#mcp-url-cmd", Input)
            name_inp.focus()
            name_inp.value = "abc"
            name_inp.cursor_position = 3
            await pilot.press("left", "x")
            await pilot.pause()
            assert name_inp.value == "abxc"

            url_inp.value = "https://example.com/mcp"
            await panel._do_add()
            status_msg = str(panel.query_one("#mcp-status", Static).render())
            assert "MCP 未启用" in status_msg
            assert "网关离线" not in status_msg

    async def check_offline() -> None:
        offline_gw = GatewayClient(base_url="http://127.0.0.1:1")
        app = _PanelHost(lambda: McpPanel(offline_gw))
        async with app.run_test(size=(100, 30)):
            panel = app.screen
            assert isinstance(panel, McpPanel)
            assert await _wait_until(lambda: panel._gateway_reachable is False)
            panel.query_one("#mcp-name", Input).value = "srv"
            panel.query_one("#mcp-url-cmd", Input).value = "https://example.com/mcp"
            await panel._do_add()
            status_msg = str(panel.query_one("#mcp-status", Static).render())
            assert "网关离线或未连接" in status_msg

    asyncio.run(check_disabled_and_cursor())
    asyncio.run(check_offline())


# ---------------------------------------------------------------------------
# 9. SettingsScreen input & toggle-row heights >= 3 + save notice
# ---------------------------------------------------------------------------


def test_settings_screen_heights_and_save_notice(tmp_path: Path, monkeypatch: Any) -> None:
    """Inputs and toggle rows have height >= 3; saving writes .env and notifies user."""
    env_file = tmp_path / ".env"
    env_file.write_text("DEEPSEEK_API_KEY=sk-old\n", encoding="utf-8")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-old")

    async def check() -> None:
        app = _PanelHost(lambda: SettingsScreen(env_file))
        async with app.run_test(size=(100, 35)) as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, SettingsScreen)
            inputs = list(screen.query(".field-input"))
            toggles = list(screen.query(".toggle-row"))
            assert inputs and toggles
            for inp in inputs:
                assert inp.outer_size.height >= 3
                assert inp.size.height >= 1
            for row in toggles:
                assert isinstance(row, Horizontal)
                assert row.outer_size.height >= 3

            screen._do_save()
            await pilot.pause()
            assert any(".env" in msg for msg in app.notifications)

    asyncio.run(check())


# ---------------------------------------------------------------------------
# 10. /thread & buffer_truncated use runs[0] / runs[:5] (newest first)
# ---------------------------------------------------------------------------


def test_buffer_truncated_uses_newest_runs_first_and_removed_commands() -> None:
    """/thread and /thinking are removed; buffer_truncated uses runs[0] newest-first."""
    from engram.backend.app.cli.commands import get_registry

    reg = get_registry()
    assert reg.get("/thread") is None
    assert reg.get("/thinking") is None
    for removed_cmd in ("/thread", "/thinking"):
        buf_removed = StringIO()
        handle_command(
            removed_cmd,
            Console(file=buf_removed, width=120),
            None,
            {"gateway_state": "online"},
            None,
        )
        assert "Unknown" in buf_removed.getvalue() or "未知" in buf_removed.getvalue()

    # TUI buffer_truncated uses runs[0]
    class _TruncAsyncGw:
        async def create_session(self, **kwargs: Any) -> dict[str, Any]:
            return {"session_id": "sess-trunc", "thread_id": "thread-trunc"}

        async def stream_execution(self, session_id: str, **kwargs: Any):
            yield SSEFrame(event="buffer_truncated", data={"dropped": 3})

        async def get_runs(self, session_id: str) -> list[dict[str, Any]]:
            return [
                {"run_id": "run-newest", "status": "running"},
                {"run_id": "run-oldest", "status": "success"},
            ]

        async def get_messages(self, session_id: str) -> list[dict[str, Any]]:
            return []

        async def aclose(self) -> None:
            return None

    class _QuietSyncGw:
        def status(self) -> dict[str, Any]:
            return {"model": "m", "mode": "lightweight", "mcp_tool_count": 0, "mcp": []}

        def sessions(self, user_id: str | None = None) -> list[dict[str, Any]]:
            return []

    async def check_tui_trunc() -> None:
        app = EngramTUI(gateway_client=_QuietSyncGw(), async_gateway_client=_TruncAsyncGw())
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.1)
            app._enter_conversation_mode()
            conv_inp = app.query_one("#conv-input", ConversationInput)
            await app.on_conversation_input_submitted(
                ConversationInput.Submitted(conv_inp, "trigger trunc")
            )
            conv = app.query_one(ConversationLog)
            assert await _wait_until(
                lambda: any("run-newest" in line.text for line in conv.lines)
            )
            rendered = "\n".join(line.text for line in conv.lines)
            assert "run-newest" in rendered
            assert "run-oldest" not in rendered

    asyncio.run(check_tui_trunc())

    # CLI main.py buffer_truncated (uses runs[0])
    class _CliSyncStub:
        def __init__(self, _url: str, token: str | None = None) -> None:
            self.token = token

        def status(self) -> dict[str, Any]:
            return {"model": "m", "provider": "p", "mode": "lightweight", "tools": []}

        def runs(self, session_id: str) -> list[dict[str, Any]]:
            return [{"run_id": f"thread-run-{i}", "status": "success"} for i in range(6)]

        def close(self) -> None:
            return None

    class _CliAsyncStub:
        def __init__(self, _url: str, token: str | None = None) -> None:
            self.token = token

        async def status(self) -> dict[str, Any]:
            return {
                "model": "m",
                "provider": "p",
                "mode": "lightweight",
                "tools": [],
                "skills": [],
                "models": [],
                "mcp_tool_count": 0,
                "context_window": 128000,
                "default_max_loop_steps": 10,
            }

        async def create_session(self, **kwargs: Any) -> dict[str, Any]:
            return {"session_id": "cli-sess", "thread_id": "cli-thread"}

        async def stream_execution(self, session_id: str, **kwargs: Any):
            yield SSEFrame(event="buffer_truncated", data={"dropped": 1})

        async def get_runs(self, session_id: str) -> list[dict[str, Any]]:
            return [
                {"run_id": "cli-run-newest", "status": "success"},
                {"run_id": "cli-run-oldest", "status": "error"},
            ]

        async def get_messages(self, session_id: str) -> list[dict[str, Any]]:
            return [{"role": "assistant", "content": "snapshot answer"}]

        async def aclose(self) -> None:
            return None

    async def check_cli_trunc() -> None:
        cli_buf = StringIO()
        cli_con = Console(file=cli_buf, width=120, force_terminal=False)
        inputs = iter(["hello", "/exit"])

        async def _next_line() -> str:
            return next(inputs)

        rc = await _run_chat_async(
            gateway_url="http://127.0.0.1:1",
            gateway_token=None,
            provider=None,
            model=None,
            client_factory=_CliSyncStub,
            async_client_factory=_CliAsyncStub,
            input_fn=_next_line,
            console=cli_con,
        )
        assert rc == 0
        cli_out = cli_buf.getvalue()
        assert "cli-run-newest" in cli_out
        assert "cli-run-oldest" not in cli_out

    asyncio.run(check_cli_trunc())


# ---------------------------------------------------------------------------
# 11. ConversationLog selection extraction (CJK cell-width) & highlight
# ---------------------------------------------------------------------------


def test_conversation_log_selection_extract_cjk_and_highlight() -> None:
    """ConversationLog extracts CJK/ASCII selections accurately and highlights in ACCENT_BRAND."""

    class _ConvApp(App):
        def compose(self):
            yield ConversationLog()

    async def check() -> None:
        app = _ConvApp()
        async with app.run_test(size=(80, 20)) as pilot:
            conv = app.query_one(ConversationLog)
            conv.write("Hello 工业风世界")
            conv.write("Line 2 测试")
            await pilot.pause()

            # "Hello "(6) + "工"(2) + "业"(2) = 10 cells
            single_sel = Selection(Offset(0, 0), Offset(10, 0))
            assert conv.get_selection(single_sel) == ("Hello 工业", "\n")

            # Multi-line: from cell 6 on line 0 ("工业风世界") to cell 9 on line 1 ("Line 2 测")
            multi_sel = Selection(Offset(6, 0), Offset(9, 1))
            assert conv.get_selection(multi_sel) == ("工业风世界\nLine 2 测", "\n")

            app.screen.selections = {conv: single_sel}
            strip = conv.render_line(0)
            brand_color = Color.parse(tui_theme.ACCENT_BRAND)
            assert any(
                seg.style is not None and seg.style.bgcolor == brand_color
                for seg in strip
            )

    asyncio.run(check())


# ---------------------------------------------------------------------------
# 12. EngramTUI drag / Shift+drag auto-copy & Esc clear selection
# ---------------------------------------------------------------------------


def test_tui_drag_and_shift_drag_auto_copy_to_clipboard(monkeypatch: Any) -> None:
    """Dragging or Shift+dragging copies active selection and Esc clears selection."""
    copied: list[tuple[str, Any]] = []

    def _fake_copy(text: str, *, app: Any = None) -> bool:
        copied.append((text, app))
        return True

    monkeypatch.setattr(tui_app_mod, "copy_text_to_clipboard", _fake_copy)

    class _QuietGw:
        def status(self) -> dict[str, Any]:
            return {"model": "m", "mode": "lightweight", "mcp_tool_count": 0, "mcp": []}

    async def check() -> None:
        app = EngramTUI(gateway_client=_QuietGw())
        async with app.run_test(size=(100, 30)) as pilot:
            assert await _wait_until(lambda: app.cli_state["gateway_state"] == "online")
            subtitle = app.query_one("#subtitle", Static)
            sub_plain = app._welcome_subtitle().plain
            app.screen.selections = {subtitle: Selection(Offset(0, 0), Offset(len(sub_plain), 0))}
            subtitle.post_message(
                events.MouseUp(
                    subtitle,
                    x=1,
                    y=0,
                    delta_x=0,
                    delta_y=0,
                    button=1,
                    shift=False,
                    meta=False,
                    ctrl=False,
                )
            )
            assert await _wait_until(lambda: len(copied) == 1)
            assert copied[0] == (sub_plain, app)

            await pilot.press("escape")
            await pilot.pause()
            assert not app.screen.selections

            app._enter_conversation_mode()
            conv = app.query_one(ConversationLog)
            conv.write("Alpha Beta 测试")
            await pilot.pause()
            app.screen.selections = {conv: Selection(Offset(0, 0), Offset(10, 0))}
            conv.post_message(
                events.MouseUp(
                    conv,
                    x=10,
                    y=0,
                    delta_x=0,
                    delta_y=0,
                    button=1,
                    shift=True,
                    meta=False,
                    ctrl=False,
                )
            )
            assert await _wait_until(lambda: len(copied) == 2)
            assert copied[1] == ("Alpha Beta", app)

            await pilot.press("escape")
            await pilot.pause()
            assert not app.screen.selections

    asyncio.run(check())


# ---------------------------------------------------------------------------
# 13. Clipboard helper invokes both native clipboard and OSC 52
# ---------------------------------------------------------------------------


def test_clipboard_helper_calls_osc52_and_native(monkeypatch: Any) -> None:
    """copy_text_to_clipboard skips empty strings and invokes native + app.copy_to_clipboard."""
    native_calls: list[str] = []

    class _FakeApp:
        def __init__(self) -> None:
            self.osc52_calls: list[str] = []

        def copy_to_clipboard(self, text: str) -> None:
            self.osc52_calls.append(text)

    monkeypatch.setattr(
        clipboard_mod,
        "_copy_native_clipboard",
        lambda text: native_calls.append(text) or True,
    )

    fake_app = _FakeApp()
    assert clipboard_mod.copy_text_to_clipboard("", app=fake_app) is False
    assert native_calls == []
    assert fake_app.osc52_calls == []

    assert clipboard_mod.copy_text_to_clipboard("hello 工业风", app=fake_app) is True
    assert native_calls == ["hello 工业风"]
    assert fake_app.osc52_calls == ["hello 工业风"]

    monkeypatch.setattr(
        clipboard_mod,
        "_copy_native_clipboard",
        lambda text: native_calls.append(text) or False,
    )
    assert clipboard_mod.copy_text_to_clipboard("osc52 fallback", app=fake_app) is True
    assert native_calls[-1] == "osc52 fallback"
    assert fake_app.osc52_calls[-1] == "osc52 fallback"


def test_uniform_tool_highlight_and_always_on_thought_fold() -> None:
    """All runtime tools highlight in amber yellow (#EAB308) and thought folding works unconditionally."""
    from engram.backend.app.cli.stream_handler import _tool_color
    from engram.backend.app.tui import theme
    from engram.backend.app.tui.conversation import _tool_style

    for tool_name in ("read_file", "write_file", "bash", "delegate_to_pi", "mcp__demo"):
        assert _tool_style(tool_name) == theme.ACCENT_WARN
        assert _tool_color(tool_name) == "#EAB308"

    async def check_thought_fold() -> None:
        app = EngramTUI()
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.1)
            app._enter_conversation_mode()
            conv = app.query_one(ConversationLog)
            conv.render_event({"type": "thinking", "content": "inspect codebase"})
            conv.render_event({"type": "answer", "content": "done"})
            conv.render_event({"type": "done", "content": ""})
            await pilot.pause()
            rendered = "\n".join(line.text for line in conv.lines)
            assert "思考:" in rendered or "Thought:" in rendered
            assert len(conv.state["thinking_log"]) == 1
            assert conv.state["thinking_log"][0]["text"] == "inspect codebase"

    asyncio.run(check_thought_fold())
