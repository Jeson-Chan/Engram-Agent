"""Tests for Ctrl+E non-blocking ExpandDrawer and complete removal of /expand."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest
from textual.widgets import Button, RichLog

from engram.backend.app.client.gateway_client import SSEFrame
from engram.backend.app.i18n import get_locale, set_locale, t
from engram.backend.app.tui import theme
from engram.backend.app.tui.app import ConversationInput, EngramTUI
from engram.backend.app.tui.conversation import ConversationLog
from engram.backend.app.tui.expand_drawer import ExpandDrawer


@pytest.fixture(autouse=True)
def _restore_locale():
    orig = get_locale()
    yield
    set_locale(orig)


async def _wait_until(predicate: Any, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return bool(predicate())


class _SyncGw:
    def status(self) -> dict[str, Any]:
        return {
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
        }

    def sessions(self, user_id: str | None = None) -> list[dict[str, Any]]:
        return []


def test_ctrl_e_toggles_drawer_open_and_collapsed() -> None:
    set_locale("en")

    async def check() -> None:
        app = EngramTUI(gateway_client=_SyncGw())
        async with app.run_test(size=(110, 34)) as pilot:
            await pilot.pause(0.1)
            app._enter_conversation_mode()
            await pilot.pause()

            drawer = app.query_one("#expand-drawer", ExpandDrawer)
            conv_inp = app.query_one("#conv-input", ConversationInput)
            conv_inp.focus()
            await pilot.pause()

            assert drawer.is_open is False

            await pilot.press("ctrl+e")
            await pilot.pause()
            assert drawer.is_open is True
            assert drawer.active_tab == "tools"
            log = drawer.query_one("#expand-drawer-log", RichLog)
            rendered = "\n".join(line.text for line in log.lines)
            assert t("drawer.empty_tools") in rendered
            assert app.focused is conv_inp

            await pilot.press("ctrl+e")
            await pilot.pause()
            assert drawer.is_open is False
            assert app.focused is conv_inp

    asyncio.run(check())


def test_ctrl_e_non_blocking_and_live_refresh_during_active_run() -> None:
    set_locale("en")

    gate_mid = asyncio.Event()
    gate_done = asyncio.Event()

    class _StreamingAsyncGw:
        def __init__(self) -> None:
            self.cancel_calls: list[str] = []

        async def create_session(self, **kwargs: Any) -> dict[str, Any]:
            return {"session_id": "sess-live", "thread_id": "thread-live"}

        async def stream_execution(self, session_id: str, **kwargs: Any):
            yield SSEFrame(event="run_started", data={"run_id": "run-live", "max_loop_steps": 5})
            yield SSEFrame(event="thinking", data={"content": "Analyzing hypothesis A..."})
            await gate_mid.wait()
            yield SSEFrame(
                event="tool_end",
                data={"tool_name": "web_search", "tool_result": "Full web_search payload 123"},
            )
            yield SSEFrame(
                event="subagent_end",
                data={
                    "subagent_id": "sub-1",
                    "status": "completed",
                    "duration_seconds": 1.1,
                    "content": "Subagent full synthesis",
                },
            )
            await gate_done.wait()
            yield SSEFrame(event="answer", data={"content": "Final streamed answer"})
            yield SSEFrame(event="done", data={})

        async def cancel(self, session_id: str) -> dict[str, Any]:
            self.cancel_calls.append(session_id)
            return {"status": "cancelled"}

        async def aclose(self) -> None:
            return None

    async def check() -> None:
        async_gw = _StreamingAsyncGw()
        app = EngramTUI(gateway_client=_SyncGw(), async_gateway_client=async_gw)
        async with app.run_test(size=(110, 34)) as pilot:
            await pilot.pause(0.1)
            app._enter_conversation_mode()
            conv = app.query_one(ConversationLog)
            drawer = app.query_one("#expand-drawer", ExpandDrawer)

            worker = app._run_research("Investigate X")
            assert await _wait_until(
                lambda: app.cli_state.get("_running") is True
                and app._active_task_kind == "research"
                and bool(conv.state.get("_thinking_buffer"))
            )

            # Open drawer while research is actively running (non-blocking)
            await pilot.press("ctrl+e")
            await pilot.pause()
            assert drawer.is_open is True
            assert drawer.active_tab == "thought"
            assert app.cli_state["_running"] is True
            assert app._active_task_kind == "research"
            assert async_gw.cancel_calls == []

            thought_btn = drawer.query_one("#tab-thought", Button)
            assert "LIVE" in str(thought_btn.label)
            log = drawer.query_one("#expand-drawer-log", RichLog)
            assert "Analyzing hypothesis A..." in "\n".join(line.text for line in log.lines)

            # Advance stream to tool_end + subagent_end while drawer stays open
            gate_mid.set()
            assert await _wait_until(lambda: len(conv.state.get("tool_results", [])) == 2)
            await pilot.pause(0.05)

            # Switch to tools tab and verify live tool_end + subagent_end output
            drawer.select_tab("tools", conv.state, app.cli_state)
            await pilot.pause()
            tools_text = "\n".join(line.text for line in log.lines)
            assert "web_search" in tools_text
            assert "Full web_search payload 123" in tools_text
            assert "subagent:sub-1" in tools_text
            assert "Subagent full synthesis" in tools_text

            # Close & reopen mid-run without cancelling
            await pilot.press("ctrl+e")
            await pilot.pause()
            assert drawer.is_open is False
            assert app.cli_state["_running"] is True

            gate_done.set()
            await worker.wait()
            await pilot.pause()
            assert app.cli_state["_running"] is False
            assert async_gw.cancel_calls == []

    asyncio.run(check())


def test_unread_report_auto_selects_report_tab_and_clears_flag() -> None:
    set_locale("en")

    async def check() -> None:
        app = EngramTUI(gateway_client=_SyncGw())
        async with app.run_test(size=(110, 34)) as pilot:
            await pilot.pause(0.1)
            app._enter_conversation_mode()
            conv = app.query_one(ConversationLog)
            drawer = app.query_one("#expand-drawer", ExpandDrawer)

            # Even if tool_results also exist, unread report takes top priority
            conv.state["tool_results"] = [{"tool": "bash", "result": "ok"}]
            app.cli_state["_last_report_markdown"] = "# Final Audit\n\nAll invariants hold."
            app.cli_state["_last_report_unexpanded"] = True

            await pilot.press("ctrl+e")
            await pilot.pause()

            assert drawer.is_open is True
            assert drawer.active_tab == "report"
            assert app.cli_state["_last_report_unexpanded"] is False
            log = drawer.query_one("#expand-drawer-log", RichLog)
            rendered = "\n".join(line.text for line in log.lines)
            assert "Final Audit" in rendered
            assert "All invariants hold." in rendered

    asyncio.run(check())


def test_tab_switching_between_report_thought_and_tools() -> None:
    set_locale("en")

    async def check() -> None:
        app = EngramTUI(gateway_client=_SyncGw())
        async with app.run_test(size=(110, 34)) as pilot:
            await pilot.pause(0.1)
            app._enter_conversation_mode()
            conv = app.query_one(ConversationLog)
            conv_inp = app.query_one("#conv-input", ConversationInput)
            conv_inp.focus()
            drawer = app.query_one("#expand-drawer", ExpandDrawer)

            conv.state["thinking_log"] = [{"ms": 420, "text": "Chain of thought detail"}]
            conv.state["tool_results"] = [{"tool": "tavily_search", "result": "Search payload"}]
            app.cli_state["_last_report_markdown"] = "# Summary\n\nReport body text"
            app.cli_state["_last_report_unexpanded"] = False

            await pilot.press("ctrl+e")
            await pilot.pause()
            # No unread report, tool_results present -> smart default is "tools"
            assert drawer.active_tab == "tools"
            log = drawer.query_one("#expand-drawer-log", RichLog)
            assert "Search payload" in "\n".join(line.text for line in log.lines)

            # Click Thought tab button
            await pilot.click("#tab-thought")
            await pilot.pause()
            assert drawer.active_tab == "thought"
            thought_text = "\n".join(line.text for line in log.lines)
            assert "420ms" in thought_text
            assert "Chain of thought detail" in thought_text
            # Clicking tab button must not steal focus from ConversationInput
            assert app.focused is conv_inp

            # Click Report tab button
            await pilot.click("#tab-report")
            await pilot.pause()
            assert drawer.active_tab == "report"
            assert "Report body text" in "\n".join(line.text for line in log.lines)
            assert app.focused is conv_inp

            # Click Tools tab button
            await pilot.click("#tab-tools")
            await pilot.pause()
            assert drawer.active_tab == "tools"
            assert "Search payload" in "\n".join(line.text for line in log.lines)

    asyncio.run(check())


def test_esc_closes_drawer_without_cancelling_active_research_run() -> None:
    set_locale("en")

    gate = asyncio.Event()

    class _SlowAsyncGw:
        def __init__(self) -> None:
            self.cancel_calls: list[str] = []

        async def create_session(self, **kwargs: Any) -> dict[str, Any]:
            return {"session_id": "sess-esc", "thread_id": "thread-esc"}

        async def stream_execution(self, session_id: str, **kwargs: Any):
            yield SSEFrame(event="run_started", data={"run_id": "run-esc", "max_loop_steps": 3})
            yield SSEFrame(event="thinking", data={"content": "Thinking slowly..."})
            await gate.wait()
            yield SSEFrame(event="answer", data={"content": "Done"})
            yield SSEFrame(event="done", data={})

        async def cancel(self, session_id: str) -> dict[str, Any]:
            self.cancel_calls.append(session_id)
            return {"status": "cancelled"}

        async def aclose(self) -> None:
            return None

    async def check() -> None:
        async_gw = _SlowAsyncGw()
        app = EngramTUI(gateway_client=_SyncGw(), async_gateway_client=async_gw)
        async with app.run_test(size=(110, 34)) as pilot:
            await pilot.pause(0.1)
            app._enter_conversation_mode()
            drawer = app.query_one("#expand-drawer", ExpandDrawer)

            worker = app._run_research("Keep running on Esc")
            assert await _wait_until(lambda: app.cli_state.get("_running") is True)

            await pilot.press("ctrl+e")
            await pilot.pause()
            assert drawer.is_open is True

            # Esc closes drawer WITHOUT cancelling active run
            await pilot.press("escape")
            await pilot.pause()
            assert drawer.is_open is False
            assert app.cli_state["_running"] is True
            assert app._active_task_kind == "research"
            assert worker.is_running is True
            assert async_gw.cancel_calls == []

            gate.set()
            await worker.wait()
            await pilot.pause()
            assert async_gw.cancel_calls == []

    asyncio.run(check())


def test_slash_expand_submitted_is_unknown_command() -> None:
    set_locale("en")

    async def check() -> None:
        app = EngramTUI(gateway_client=_SyncGw())
        async with app.run_test(size=(110, 34)) as pilot:
            await pilot.pause(0.1)
            app._enter_conversation_mode()
            conv = app.query_one(ConversationLog)
            conv_inp = app.query_one("#conv-input", ConversationInput)
            drawer = app.query_one("#expand-drawer", ExpandDrawer)

            await app.on_conversation_input_submitted(
                ConversationInput.Submitted(conv_inp, "/expand")
            )
            await pilot.pause()

            assert drawer.is_open is False
            rendered = "\n".join(line.text for line in conv.lines)
            assert "Unknown command: /expand" in rendered

    asyncio.run(check())


def test_memory_recall_event_renders_summary_and_populates_drawer() -> None:
    set_locale("zh")

    async def check() -> None:
        app = EngramTUI(gateway_client=_SyncGw())
        async with app.run_test(size=(110, 34)) as pilot:
            await pilot.pause(0.1)
            app._enter_conversation_mode()
            conv = app.query_one(ConversationLog)
            drawer = app.query_one("#expand-drawer", ExpandDrawer)

            conv.render_event({
                "type": "memory_recall",
                "content": "Recalled 1 memories",
                "tool_name": None,
                "tool_args": None,
                "tool_result": None,
                "msg_id": None,
                "memories": [
                    {
                        "id": "mem-12345678",
                        "type": "semantic",
                        "score": 0.88,
                        "similarity": 0.91,
                        "strength": 0.81,
                        "content": "项目测试需使用 D:\\Python\\Python312\\python.exe",
                    }
                ],
            })
            await pilot.pause()
            conv_text = "\n".join(line.text for line in conv.lines)
            assert "记忆召回 (1)" in conv_text
            assert len(conv.state["recalled_memories"]) == 1

            await pilot.press("ctrl+e")
            await pilot.pause()
            assert drawer.is_open is True
            assert drawer.active_tab == "memory"
            assert "记忆 (1)" in str(drawer.query_one("#tab-memory").label)

    asyncio.run(check())


def test_expand_drawer_tabs_have_visible_content_region_and_active_style() -> None:
    async def check() -> None:
        for locale in ("zh", "en"):
            set_locale(locale)
            for size in ((110, 34), (80, 24)):
                app = EngramTUI(gateway_client=_SyncGw())
                async with app.run_test(size=size) as pilot:
                    await pilot.pause(0.1)
                    app._enter_conversation_mode()
                    conv = app.query_one(ConversationLog)
                    drawer = app.query_one("#expand-drawer", ExpandDrawer)

                    conv.state["tool_results"] = [{"tool": "bash", "result": "ok"}]
                    conv.state["thinking_log"] = [{"ms": 120, "text": "think"}]
                    conv.state["recalled_memories"] = [
                        {"type": "episodic", "content": "mem", "score": 0.9, "similarity": 0.8, "strength": 0.7, "id": "abc"}
                    ]
                    app.cli_state["_last_report_markdown"] = "# Report\nbody"
                    app.cli_state["_last_report_unexpanded"] = False

                    await pilot.press("ctrl+e")
                    await pilot.pause()
                    assert drawer.is_open is True
                    assert drawer.active_tab == "tools"

                    hdr = drawer.query_one("#expand-drawer-header")
                    tab_ids = ("#tab-report", "#tab-thought", "#tab-tools", "#tab-memory")
                    tabs = [drawer.query_one(tid, Button) for tid in tab_ids]

                    for idx, btn in enumerate(tabs):
                        assert btn.region.height == 1
                        assert btn.content_region.height == 1
                        assert btn.region.y == hdr.content_region.y
                        assert btn.region.right <= hdr.content_region.right
                        if idx > 0:
                            assert tabs[idx - 1].region.right <= btn.region.x

                    report_btn = tabs[0]
                    tools_btn = tabs[2]
                    memory_btn = tabs[3]
                    assert tools_btn.styles.background.hex.upper() == theme.ACCENT_BRAND.upper()
                    assert report_btn.styles.background.hex.upper() == theme.SURFACE_ALT.upper()

                    await pilot.click("#tab-memory")
                    await pilot.pause()
                    assert drawer.active_tab == "memory"
                    assert memory_btn.styles.background.hex.upper() == theme.ACCENT_BRAND.upper()
                    assert tools_btn.styles.background.hex.upper() == theme.SURFACE_ALT.upper()

    asyncio.run(check())
