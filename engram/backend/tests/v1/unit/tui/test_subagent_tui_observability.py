"""Batch C regression tests: TUI industrial subagent telemetry, Inspector, Settings & Docs."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from textual.app import App
from textual.containers import Container
from textual.widgets import Input, RichLog, Static, Switch

from engram.backend.app.client.gateway_client import SSEFrame
from engram.backend.app.i18n import get_locale, set_locale
from engram.backend.app.tui.app import EngramTUI
from engram.backend.app.tui.cockpit import GatewayClient, InspectorPanel
from engram.backend.app.tui.conversation import ConversationLog
from engram.backend.app.tui.expand_drawer import ExpandDrawer
from engram.backend.app.tui.settings_screen import SettingsScreen


@pytest.fixture(autouse=True)
def _restore_locale():
    orig = get_locale()
    yield
    set_locale(orig)


class _Host(App):
    def __init__(self, factory: Any) -> None:
        super().__init__()
        self._factory = factory
        self.dismissed: list[Any] = []

    def compose(self):
        yield Container()

    def on_mount(self) -> None:
        self.push_screen(self._factory(), callback=self.dismissed.append)


class _ConvHost(App):
    def compose(self):
        yield ConversationLog()
        yield ExpandDrawer(id="expand-drawer")


class _StatusGw:
    def __init__(self, status_payload: dict[str, Any] | None = None) -> None:
        self._status = status_payload or {
            "model": "deepseek-chat",
            "provider": "deepseek",
            "mode": "expert",
            "context_window": 128000,
            "mcp_tool_count": 0,
            "mcp": [],
            "skills": [],
            "models": [],
            "tools": [],
            "startup_warnings": [],
            "multiagent": {
                "enabled": True,
                "specialists": ["subagent"],
                "max_concurrent": 3,
                "expert_only": True,
            },
        }

    def status(self) -> dict[str, Any]:
        return dict(self._status)

    def sessions(self, user_id: str | None = None) -> list[dict[str, Any]]:
        return []


def test_conversation_log_subagent_events_and_expand() -> None:
    """ConversationLog ignores subagent_progress, renders start/end cards, and populates ExpandDrawer."""
    set_locale("en")

    async def check() -> None:
        app = _ConvHost()
        async with app.run_test(size=(120, 30)) as pilot:
            conv = app.query_one(ConversationLog)
            conv.clear()

            # 1) subagent_progress alone is ignored (no lines written, round stays inactive)
            conv.render_event({
                "type": "subagent_progress",
                "subagent_id": "sub-1",
                "tool_name": "web_search",
                "step": 2,
                "content": "step 2",
            })
            await pilot.pause()
            assert len(conv.lines) == 0
            assert conv.state["_round_active"] is False

            # 2) subagent_start renders left-bar compact line with <=90-char preview
            long_goal = "Investigate " + ("x" * 100)
            conv.render_event({
                "type": "subagent_start",
                "subagent_id": "sub-1",
                "goal": long_goal,
            })
            await pilot.pause()
            start_lines = "\n".join(line.text for line in conv.lines)
            assert "┃ Subagent [sub-1]" in start_lines
            assert "…" in start_lines

            # 3) subagent_progress mid-round is still ignored in ConversationLog
            before_count = len(conv.lines)
            conv.render_event({
                "type": "subagent_progress",
                "subagent_id": "sub-1",
                "tool_name": "tavily_search",
                "step": 3,
                "content": "running tavily_search",
            })
            await pilot.pause()
            assert len(conv.lines) == before_count

            # 4) subagent_end for completed, cancelled, and failed
            full_report = "Line1\nLine2 " + ("detail " * 25)
            conv.render_event({
                "type": "subagent_end",
                "subagent_id": "sub-1",
                "status": "completed",
                "duration_seconds": 2.34,
                "content": full_report,
            })
            conv.render_event({
                "type": "subagent_end",
                "subagent_id": "sub-2",
                "status": "cancelled",
                "duration_seconds": 1.0,
                "content": "Cancelled by user",
            })
            conv.render_event({
                "type": "subagent_end",
                "subagent_id": "sub-3",
                "status": "failed",
                "duration_seconds": 0.5,
                "tool_result": "Timeout error",
            })
            await pilot.pause()

            rendered = "\n".join(line.text for line in conv.lines)
            assert "┃ ✓ Subagent done [sub-1] · 2.3s" in rendered
            assert "┃ ■ Subagent cancelled [sub-2] · 1.0s — Cancelled by user" in rendered
            assert "┃ ✗ Subagent failed [sub-3] · 0.5s — Timeout error" in rendered

            # Full results captured for Ctrl+E ExpandDrawer
            assert conv.state["tool_results"][0] == {
                "tool": "subagent:sub-1",
                "result": full_report.strip(),
            }
            assert conv.state["tool_results"][1]["tool"] == "subagent:sub-2"
            assert conv.state["tool_results"][2] == {
                "tool": "subagent:sub-3",
                "result": "Timeout error",
            }

            drawer = app.query_one("#expand-drawer", ExpandDrawer)
            drawer.open_smart(conv.state, {})
            drawer_log = drawer.query_one("#expand-drawer-log", RichLog)
            for _ in range(25):
                await pilot.pause(0.02)
                if drawer_log.lines:
                    break
            assert drawer.is_open is True
            assert drawer.active_tab == "tools"
            expanded = "\n".join(line.text for line in drawer_log.lines)
            assert "subagent:sub-1" in expanded
            assert "Line1" in expanded
            assert "Line2 detail" in expanded

    asyncio.run(check())


def test_exec_panel_live_subagent_telemetry_and_sse_stream() -> None:
    """EngramTUI tracks _active_subagents, renders 1 vs N subagents in #exec-panel, and clears."""
    set_locale("en")

    class _FakeStreamAsyncGw:
        def __init__(self, frames: list[SSEFrame]) -> None:
            self._frames = frames

        async def create_session(self, **kwargs: Any) -> dict[str, Any]:
            return {"session_id": "sess-sub-1", "thread_id": "thread-sub-1"}

        async def stream_execution(self, session_id: str, **kwargs: Any):
            for frame in self._frames:
                yield frame

        async def aclose(self) -> None:
            return None

    async def check() -> None:
        frames = [
            SSEFrame(event="run_started", data={"run_id": "run-1", "max_loop_steps": 10}),
            SSEFrame(
                event="subagent_start",
                data={"subagent_id": "sub-a", "goal": "Research topic A"},
            ),
            SSEFrame(
                event="subagent_progress",
                data={"subagent_id": "sub-a", "tool_name": "web_search", "step": 2},
            ),
            SSEFrame(
                event="subagent_end",
                data={
                    "subagent_id": "sub-a",
                    "status": "completed",
                    "duration_seconds": 1.2,
                    "content": "Topic A summary",
                },
            ),
            SSEFrame(event="answer", data={"content": "Final answer"}),
            SSEFrame(event="done", data={}),
        ]
        app = EngramTUI(
            gateway_client=_StatusGw(),
            async_gateway_client=_FakeStreamAsyncGw(frames),
        )
        async with app.run_test(size=(110, 32)) as pilot:
            await pilot.pause(0.1)
            app._enter_conversation_mode()
            exec_panel = app.query_one("#exec-panel", Static)
            strip = app.query_one("#subagent-strip", Static)

            # Idle / no active subagents -> #subagent-strip hidden (0 rows)
            assert not strip.has_class("visible")
            assert str(strip.render()) == ""

            # Single subagent -> #subagent-strip renders SUB row; #exec-panel keeps Lead focus
            app._start_activity_telemetry(label="Round 1/10 · running", phase="round_start")
            app._active_subagents["s1"] = {
                "goal": "Research Topic 1",
                "tool_name": "",
                "step": 0,
                "specialist": "subagent",
                "status": "running",
                "started_at": 0.0,
            }
            app._render_subagent_strip()
            app._render_exec_panel()
            assert strip.has_class("visible")
            assert "SUB s1" in str(strip.render())
            assert "Round 1/10 · running" in str(exec_panel.render())

            app._active_subagents["s1"]["step"] = 2
            app._render_subagent_strip()
            assert "step 2" in str(strip.render())

            app._active_subagents["s1"]["tool_name"] = "bash"
            app._render_subagent_strip()
            assert "bash (step 2)" in str(strip.render())

            # Multi subagent + Pi -> each active row shown distinctly
            app._active_subagents["pi-2"] = {
                "goal": "Write tests",
                "tool_name": "waiting sandbox lock",
                "step": 0,
                "specialist": "pi",
                "parent_subagent_id": "s1",
                "status": "queued",
                "started_at": 0.0,
            }
            app._render_subagent_strip()
            strip_text = str(strip.render())
            assert "SUB s1" in strip_text
            assert "↳PI s1→pi-2" in strip_text
            assert "waiting sandbox lock" in strip_text

            app._active_subagents.pop("s1")
            app._active_subagents.pop("pi-2")
            app._stop_activity_telemetry()
            assert app._active_subagents == {}
            assert not strip.has_class("visible")
            assert str(strip.render()) == ""
            assert str(exec_panel.render()) == ""

            # End-to-end SSE frame handling in _run_research
            worker = app._run_research("Compare A and B")
            await worker.wait()
            await pilot.pause()

            assert app._active_subagents == {}
            assert str(exec_panel.render()) == ""
            conv = app.query_one(ConversationLog)
            log_text = "\n".join(line.text for line in conv.lines)
            assert "Subagent [sub-a]" in log_text
            assert "Subagent done [sub-a] · 1.2s — Topic A summary" in log_text
            assert "Final answer" in log_text
            assert conv.state["tool_results"] == [
                {"tool": "subagent:sub-a", "result": "Topic A summary"}
            ]

    asyncio.run(check())


async def _wait_until(predicate: Any, timeout: float = 8.0) -> bool:
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return bool(predicate())


def test_inspector_displays_multiagent_summary_and_status_cache(monkeypatch: Any) -> None:
    """InspectorPanel renders Multi-Agent summary from /status and cli_state cache."""
    set_locale("en")

    async def check() -> None:
        # 1) EngramTUI caches status["multiagent"] into cli_state
        tui = EngramTUI(gateway_client=_StatusGw())
        async with tui.run_test(size=(100, 30)) as pilot:
            assert await _wait_until(lambda: bool(tui.cli_state.get("multiagent")))
            assert tui.cli_state["multiagent"] == {
                "enabled": True,
                "specialists": ["subagent"],
                "max_concurrent": 3,
                "expert_only": True,
            }

        # 2) InspectorPanel online with enabled=True
        gw = GatewayClient(base_url="http://127.0.0.1:1")
        monkeypatch.setattr(
            gw,
            "status",
            lambda: {
                "model": "deepseek-chat",
                "provider": "deepseek",
                "mode": "expert",
                "skills": [],
                "mcp": [],
                "multiagent": {
                    "enabled": True,
                    "specialists": ["subagent", "pi"],
                    "max_concurrent": 5,
                    "expert_only": True,
                },
            },
        )
        monkeypatch.setattr(gw, "capabilities", lambda **kw: None)
        app = _Host(lambda: InspectorPanel(gw, {"multiagent": {}}))
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, InspectorPanel)
            assert await _wait_until(lambda: bool(screen.rendered_text))
            assert "Multi-Agent: on (subagent,pi · max=5 · Expert)" in screen.rendered_text

        # 3) InspectorPanel offline falls back to cached cli_state["multiagent"] (disabled)
        offline_gw = GatewayClient(base_url="http://127.0.0.1:1")
        monkeypatch.setattr(offline_gw, "status", lambda: None)
        monkeypatch.setattr(offline_gw, "capabilities", lambda **kw: None)
        app2 = _Host(
            lambda: InspectorPanel(
                offline_gw,
                {"multiagent": {"enabled": False, "specialists": [], "max_concurrent": 3}},
            )
        )
        async with app2.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            screen2 = app2.screen
            assert isinstance(screen2, InspectorPanel)
            assert await _wait_until(lambda: bool(screen2.rendered_text))
            assert "Multi-Agent: off" in screen2.rendered_text

    asyncio.run(check())


def test_settings_screen_section5_multiagent_controls_and_persistence(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """SettingsScreen renders Section 5 multi-agent controls, loads defaults/values, and saves .env."""
    env_file = tmp_path / ".env"
    env_file.write_text("DEEPSEEK_API_KEY=sk-test\n", encoding="utf-8")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    for key in (
        "ENGRAM_MULTIAGENT_ENABLED",
        "ENGRAM_MULTIAGENT_MAX_CONCURRENT",
        "ENGRAM_MULTIAGENT_SUBAGENT_TOOL_GROUPS",
    ):
        monkeypatch.delenv(key, raising=False)

    async def check_defaults_and_save() -> None:
        app = _Host(lambda: SettingsScreen(env_file))
        async with app.run_test(size=(110, 40)) as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, SettingsScreen)

            sw = screen.query_one("#toggle-ENGRAM_MULTIAGENT_ENABLED", Switch)
            conc_in = screen.query_one("#input-ENGRAM_MULTIAGENT_MAX_CONCURRENT", Input)
            groups_in = screen.query_one("#input-ENGRAM_MULTIAGENT_SUBAGENT_TOOL_GROUPS", Input)

            assert sw.value is True
            assert conc_in.value == ""
            assert conc_in.placeholder == "3"
            assert groups_in.value == ""
            assert groups_in.placeholder == "core"

            # Modify values and save
            sw.value = False
            conc_in.value = "5"
            groups_in.value = "core,sandbox"
            screen._do_save()
            await pilot.pause()
            assert app.dismissed == [True]

    asyncio.run(check_defaults_and_save())
    saved = env_file.read_text(encoding="utf-8")
    assert "ENGRAM_MULTIAGENT_ENABLED=false" in saved
    assert "ENGRAM_MULTIAGENT_MAX_CONCURRENT=5" in saved
    assert "ENGRAM_MULTIAGENT_SUBAGENT_TOOL_GROUPS=core,sandbox" in saved

    # Re-open SettingsScreen to confirm persisted values load back
    async def check_reload() -> None:
        app = _Host(lambda: SettingsScreen(env_file))
        async with app.run_test(size=(110, 40)) as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, SettingsScreen)
            assert screen.query_one("#toggle-ENGRAM_MULTIAGENT_ENABLED", Switch).value is False
            assert screen.query_one("#input-ENGRAM_MULTIAGENT_MAX_CONCURRENT", Input).value == "5"
            assert (
                screen.query_one("#input-ENGRAM_MULTIAGENT_SUBAGENT_TOOL_GROUPS", Input).value
                == "core,sandbox"
            )

    asyncio.run(check_reload())


def test_tui_pi_parent_subagent_attribution_rendering() -> None:
    """ConversationLog and #exec-panel render [sub-xxxx -> pi-yyyy] when parent_subagent_id is set."""
    set_locale("en")

    async def check_conv() -> None:
        app = _ConvHost()
        async with app.run_test(size=(120, 30)) as pilot:
            conv = app.query_one(ConversationLog)
            conv.clear()
            conv.render_event({
                "type": "subagent_start",
                "subagent_id": "pi-2",
                "parent_subagent_id": "sub-1",
                "goal": "Implement module",
            })
            conv.render_event({
                "type": "subagent_end",
                "subagent_id": "pi-2",
                "parent_subagent_id": "sub-1",
                "status": "completed",
                "duration_seconds": 1.5,
                "content": "Implemented",
            })
            await pilot.pause()
            rendered = "\n".join(line.text for line in conv.lines)
            assert "┃ Pi dispatch [sub-1 → pi-2]" in rendered
            assert "┃ ✓ Pi done [sub-1 → pi-2] · 1.5s" in rendered

    asyncio.run(check_conv())

    async def check_subagent_strip_and_direct_pi() -> None:
        app = EngramTUI(gateway_client=_StatusGw())
        async with app.run_test(size=(110, 32)) as pilot:
            await pilot.pause(0.05)
            app._enter_conversation_mode()
            strip = app.query_one("#subagent-strip", Static)
            app._start_activity_telemetry(label="Round 1/10 · running", phase="round_start")
            app._active_subagents["pi-5678"] = {
                "goal": "edit",
                "tool_name": "waiting sandbox lock",
                "step": 0,
                "status": "queued",
                "specialist": "pi",
                "parent_subagent_id": "sub-1234",
                "started_at": 0.0,
            }
            app._active_subagents["pi-solo"] = {
                "goal": "direct pi",
                "tool_name": "read",
                "step": 1,
                "status": "running",
                "specialist": "pi",
                "started_at": 0.0,
            }
            app._render_subagent_strip()
            rendered = str(strip.render())
            assert "↳PI sub-1234→pi-5678" in rendered
            assert "waiting sandbox lock" in rendered
            assert "PI pi-solo" in rendered
            assert "read (step 1)" in rendered
            app._stop_activity_telemetry()
            assert not strip.has_class("visible")

    asyncio.run(check_subagent_strip_and_direct_pi())
