"""Batch B TUI regression tests: exact drag selection, zero-blue theme,
no-auto-create session delete, and industrial telemetry motion.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from rich.color import Color
from textual import events
from textual.widgets import ListView, Static

from engram.backend.app.i18n import get_locale, set_locale
from engram.backend.app.tui import app as tui_app_mod
from engram.backend.app.tui import theme as tui_theme
from engram.backend.app.tui.app import (
    _PULSE_FRAMES,
    _SPINNER_FRAMES,
    ConversationInput,
    EngramTUI,
)
from engram.backend.app.tui.cockpit import SessionSwitcher
from engram.backend.app.tui.conversation import ConversationLog
from engram.backend.app.tui.status_bar import StatusBar


async def _wait_until(predicate: Any, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return bool(predicate())


class _QuietSyncGw:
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
        return []


# ---------------------------------------------------------------------------
# B1: Exact Mouse Drag Selection in ConversationLog (no SELECT_ALL bug)
# ---------------------------------------------------------------------------


def test_conversation_log_exact_drag_selection_and_copy(monkeypatch: Any) -> None:
    """Dragging across 'world' on line 1 extracts only 'world' (not full log) and copies it."""
    copied: list[tuple[str, Any]] = []

    def _fake_copy(text: str, *, app: Any = None) -> bool:
        copied.append((text, app))
        return True

    monkeypatch.setattr(tui_app_mod, "copy_text_to_clipboard", _fake_copy)

    async def check() -> None:
        app = EngramTUI(gateway_client=_QuietSyncGw())
        async with app.run_test(size=(100, 30)) as pilot:
            assert await _wait_until(lambda: app.cli_state["gateway_state"] == "online")
            app._enter_conversation_mode()
            conv = app.query_one(ConversationLog)
            conv.clear()
            conv.write("alpha beta gamma")
            conv.write("hello world line")
            conv.write("omega theta zeta")
            await pilot.pause()

            gx0 = conv.gutter.left
            gy0 = conv.gutter.top
            # "hello world line" is line index 1; "world" occupies cells 6..10 inclusive
            conv.post_message(
                events.MouseDown(
                    conv,
                    x=gx0 + 6,
                    y=gy0 + 1,
                    delta_x=0,
                    delta_y=0,
                    button=1,
                    shift=False,
                    meta=False,
                    ctrl=False,
                )
            )
            await pilot.pause()
            conv.post_message(
                events.MouseMove(
                    conv,
                    x=gx0 + 10,
                    y=gy0 + 1,
                    delta_x=4,
                    delta_y=0,
                    button=1,
                    shift=False,
                    meta=False,
                    ctrl=False,
                )
            )
            await pilot.pause()
            assert app.screen.get_selected_text() == "world"

            conv.post_message(
                events.MouseUp(
                    conv,
                    x=gx0 + 10,
                    y=gy0 + 1,
                    delta_x=0,
                    delta_y=0,
                    button=1,
                    shift=False,
                    meta=False,
                    ctrl=False,
                )
            )
            assert await _wait_until(lambda: len(copied) == 1)
            assert copied[0] == ("world", app)
            assert app.screen.get_selected_text() == "world"

            # Plain click (no drag) clears selection without copying
            conv.post_message(
                events.MouseDown(
                    conv,
                    x=gx0 + 2,
                    y=gy0 + 0,
                    delta_x=0,
                    delta_y=0,
                    button=1,
                    shift=False,
                    meta=False,
                    ctrl=False,
                )
            )
            conv.post_message(
                events.MouseUp(
                    conv,
                    x=gx0 + 2,
                    y=gy0 + 0,
                    delta_x=0,
                    delta_y=0,
                    button=1,
                    shift=False,
                    meta=False,
                    ctrl=False,
                )
            )
            await pilot.pause()
            assert not app.screen.selections
            assert len(copied) == 1

    asyncio.run(check())


# ---------------------------------------------------------------------------
# B2: Zero-Blue Industrial Brutalism Global Theme
# ---------------------------------------------------------------------------


def test_zero_blue_industrial_brutalism_global_theme() -> None:
    """EngramTUI registers and activates engram-brutalism with zero #0178D4 blue leakage."""
    assert tui_theme.BRUTALISM_THEME.name == "engram-brutalism"
    assert tui_theme.BRUTALISM_THEME.primary == tui_theme.ACCENT_ORANGE
    assert tui_theme.BRUTALISM_THEME.primary == "#EA580C"
    assert tui_theme.BRUTALISM_THEME.accent == tui_theme.ACCENT_BRAND

    async def check() -> None:
        app = EngramTUI(gateway_client=_QuietSyncGw())
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.05)
            assert "engram-brutalism" in app.available_themes
            assert app.theme == "engram-brutalism"
            assert app.current_theme.primary == "#EA580C"
            css_vars = {k: str(v).lower() for k, v in app.get_css_variables().items()}
            assert "#0178d4" not in css_vars.values()
            assert "#004578" not in css_vars.values()
            primary_triplet = Color.parse(css_vars["primary"]).get_truecolor()
            assert primary_triplet.red >= 0xE0 and primary_triplet.blue <= 0x20

    asyncio.run(check())


# ---------------------------------------------------------------------------
# B3: Delete Active & Inactive Sessions Never Auto-Creates
# ---------------------------------------------------------------------------


def test_delete_active_and_inactive_sessions_never_auto_creates() -> None:
    """Deleting active session exits to welcome-mode; deleting non-active stays in switcher; neither creates."""

    class _SessionDeleteGw(_QuietSyncGw):
        def __init__(self) -> None:
            self.records: list[dict[str, Any]] = [
                {
                    "session_id": "sess-active-1",
                    "thread_id": "thread-1",
                    "user_id": "default-user",
                    "metadata": {"title": "Active One"},
                },
                {
                    "session_id": "sess-other-2",
                    "thread_id": "thread-2",
                    "user_id": "default-user",
                    "metadata": {"title": "Other Two"},
                },
            ]
            self.deleted: list[str] = []
            self.created: list[dict[str, Any]] = []

        def sessions(self, user_id: str | None = None) -> list[dict[str, Any]]:
            return list(self.records)

        def delete_session(self, session_id: str) -> bool:
            self.deleted.append(session_id)
            self.records = [r for r in self.records if r["session_id"] != session_id]
            return True

        def create_session(self, **kwargs: Any) -> dict[str, Any]:
            self.created.append(dict(kwargs))
            return {"session_id": "unexpected", "thread_id": "unexpected"}

    class _EmptyAsyncGw:
        async def get_messages(self, session_id: str) -> list[dict[str, Any]]:
            return []

        async def aclose(self) -> None:
            return None

    async def check() -> None:
        gw = _SessionDeleteGw()
        app = EngramTUI(gateway_client=gw, async_gateway_client=_EmptyAsyncGw())
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.1)
            # Pick sess-active-1 as active session
            app._on_session_picked(gw.records[0])
            assert await _wait_until(
                lambda: app.has_class("conversation-mode")
                and app._gateway_session_id == "sess-active-1"
            )

            # 1) Delete non-active session (sess-other-2) -> stay in SessionSwitcher
            await pilot.press("ctrl+k")
            assert await _wait_until(lambda: isinstance(app.screen, SessionSwitcher))
            switcher = app.screen
            assert await _wait_until(
                lambda: len(switcher.query_one("#switcher-list", ListView).children) >= 3
            )
            lv = switcher.query_one("#switcher-list", ListView)
            lv.index = 1
            await pilot.pause()
            await pilot.press("d")
            await pilot.pause()
            await pilot.press("y")
            assert await _wait_until(lambda: gw.deleted == ["sess-other-2"])
            assert isinstance(app.screen, SessionSwitcher)
            assert app._gateway_session_id == "sess-active-1"
            assert gw.created == []

            # 2) Delete active session (sess-active-1) -> return to welcome-mode, no create_session
            lv.index = 0
            await pilot.pause()
            await pilot.press("d")
            await pilot.pause()
            await pilot.press("y")
            assert await _wait_until(
                lambda: gw.deleted == ["sess-other-2", "sess-active-1"]
                and app.has_class("welcome-mode")
            )
            assert not app.has_class("conversation-mode")
            assert app._gateway_session_id is None
            assert app.active_thread_id == ""
            assert gw.created == []

    asyncio.run(check())


# ---------------------------------------------------------------------------
# B4: Industrial Hardware Telemetry Motion & Consolidate Cooled Metric
# ---------------------------------------------------------------------------


def test_industrial_telemetry_motion_and_async_command_panel() -> None:
    """Verify StatusBar [●]/[○], pulse frames, live Thinking spinner, and /memory consolidate cooled."""
    orig_locale = get_locale()
    set_locale("zh")

    class _ConsolidateAsyncGw:
        def __init__(self, gate: asyncio.Event) -> None:
            self._gate = gate

        async def consolidate_memory(self, **kwargs: Any) -> dict[str, Any]:
            await self._gate.wait()
            return {"encoded_count": 2, "consolidated": 1, "cooled_count": 4}

        async def aclose(self) -> None:
            return None

    async def check() -> None:
        gate = asyncio.Event()
        app = EngramTUI(
            gateway_client=_QuietSyncGw(),
            async_gateway_client=_ConsolidateAsyncGw(gate),
        )
        try:
            async with app.run_test(size=(110, 32)) as pilot:
                await pilot.pause(0.1)
                app._enter_conversation_mode()
                conv = app.query_one(ConversationLog)
                sb = app.query_one(StatusBar)
                exec_panel = app.query_one("#exec-panel", Static)

                # Direct telemetry lifecycle & tick progression
                app._start_activity_telemetry(label="Round 1/4 · running", phase="round_start")
                assert app._telemetry_timer is not None
                assert app.has_class("running")
                assert app.cli_state["_running"] is True
                sb_0 = str(sb.render().columns[0])
                ep_0 = str(exec_panel.render())
                assert "[●]" in sb_0
                assert _PULSE_FRAMES[0] in ep_0

                # Tick 1 -> [○] and pulse frame 1 + stopwatch MM:SS
                app._on_telemetry_tick()
                sb_1 = str(sb.render().columns[0])
                ep_1 = str(exec_panel.render())
                assert "[○]" in sb_1
                assert "00:" in sb_1
                assert _PULSE_FRAMES[1] in ep_1
                assert "00:" in ep_1

                # Live thinking spinner when _thinking_t0 is active
                conv.state["_thinking_t0"] = time.monotonic() - 1.5
                app._on_telemetry_tick()
                ep_2 = str(exec_panel.render())
                expected_spin = _SPINNER_FRAMES[app._telemetry_tick % len(_SPINNER_FRAMES)]
                assert f"Thinking {expected_spin}" in ep_2
                conv.state["_thinking_t0"] = None

                app._stop_activity_telemetry()
                assert app._telemetry_timer is None
                assert not app.has_class("running")
                assert app.cli_state["_running"] is False
                assert str(exec_panel.render()) == ""

                # Async slash command (/memory consolidate) drives telemetry + reports cooled_count
                conv_inp = app.query_one("#conv-input", ConversationInput)
                await app.on_conversation_input_submitted(
                    ConversationInput.Submitted(conv_inp, "/memory consolidate")
                )
                assert await _wait_until(
                    lambda: app._active_task_kind == "command"
                    and app._exec_state is not None
                    and app.has_class("running")
                )
                assert app._telemetry_timer is not None
                assert "running /memory" in str(exec_panel.render())

                gate.set()
                assert await _wait_until(lambda: app._active_task_kind is None)
                assert app._telemetry_timer is None
                assert str(exec_panel.render()) == ""
                rendered = "\n".join(line.text for line in conv.lines)
                assert "新增 2 条，巩固 1 次，降冷 4 条" in rendered
        finally:
            gate.set()
            set_locale(orig_locale)

    asyncio.run(check())
