"""Batch B2-B5 回归：手动记忆触发、Round X/Y 实时进度、/report 紧凑卡片与 /skill info 中文表格。"""

from __future__ import annotations

import asyncio
import time
from io import StringIO
from typing import Any

from rich.console import Console
from textual.app import App
from textual.containers import Container
from textual.widgets import Input, RichLog, Select, Static

from engram.backend.app.cli.commands import get_registry, handle_command
from engram.backend.app.cli.main import _run_chat_async
from engram.backend.app.client.gateway_client import SSEFrame
from engram.backend.app.tui.app import ConversationInput, EngramTUI
from engram.backend.app.tui.cockpit import AddMemoryPrompt, GatewayClient, MemoryPanel
from engram.backend.app.tui.conversation import ConversationLog
from engram.backend.app.tui.expand_drawer import ExpandDrawer
from engram.backend.app.tui.status_bar import StatusBar


class _PanelHost(App):
    def __init__(self, factory: Any) -> None:
        super().__init__()
        self._factory = factory

    def compose(self):
        yield Container()

    def on_mount(self) -> None:
        self.push_screen(self._factory())


async def _wait_until(predicate: Any, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return bool(predicate())


# ---------------------------------------------------------------------------
# B2: Manual Memory Triggers (cockpit + TUI + CLI commands)
# ---------------------------------------------------------------------------


def test_cockpit_memory_panel_add_and_consolidate(monkeypatch: Any) -> None:
    created_calls: list[dict[str, Any]] = []
    consolidate_calls: list[dict[str, Any]] = []

    class _CoreStub:
        def memory_stats(self, user_id: str | None = None) -> dict[str, Any]:
            return {"total": len(created_calls), "hot": 0, "cold": 0, "tiered": False}

        def memory_traces(
            self, user_id: str | None = None, q: str | None = None, limit: int = 50
        ) -> list[dict[str, Any]]:
            return [
                {
                    "id": f"tr-{i}",
                    "type": c["type"],
                    "content": c["content"],
                }
                for i, c in enumerate(created_calls, 1)
            ]

        def create_memory_trace(
            self,
            *,
            content: str,
            type: str = "episodic",
            importance: float = 0.7,
            user_id: str = "default-user",
            thread_id: str | None = None,
        ) -> dict[str, Any]:
            rec = {
                "id": f"tr-{len(created_calls) + 1}",
                "content": content,
                "type": type,
                "importance": importance,
                "user_id": user_id,
            }
            created_calls.append(rec)
            return rec

        def consolidate_memory(
            self,
            *,
            session_id: str | None = None,
            user_id: str | None = None,
            force: bool = True,
        ) -> dict[str, Any]:
            consolidate_calls.append(
                {"session_id": session_id, "user_id": user_id, "force": force}
            )
            return {"encoded_count": 2, "consolidated": 1}

    gw = GatewayClient(base_url="http://127.0.0.1:1", core_client=_CoreStub())  # type: ignore[arg-type]

    async def check() -> None:
        app = _PanelHost(lambda: MemoryPanel(gw, "u1", session_id="sess-42"))
        async with app.run_test(size=(100, 32)) as pilot:
            panel = app.screen
            assert isinstance(panel, MemoryPanel)
            title = str(panel.query_one("#memory-title", Static).render())
            assert "a 添加" in title and "s 巩固" in title
            assert await _wait_until(lambda: bool(panel.rendered_text))

            # 按 a 弹出 AddMemoryPrompt 并提交
            await pilot.press("a")
            await pilot.pause()
            prompt = app.screen
            assert isinstance(prompt, AddMemoryPrompt)
            prompt.query_one("#add-memory-input", Input).value = "用户偏好简洁中文报告"
            prompt.query_one("#add-memory-type", Select).value = "semantic"
            await pilot.press("enter")
            assert await _wait_until(lambda: len(created_calls) == 1)
            assert created_calls[0]["content"] == "用户偏好简洁中文报告"
            assert created_calls[0]["type"] == "semantic"

            # 按 s 触发巩固
            await pilot.press("s")
            assert await _wait_until(lambda: len(consolidate_calls) == 1)
            assert consolidate_calls[0] == {
                "session_id": "sess-42",
                "user_id": "u1",
                "force": True,
            }
            note = str(panel.query_one("#memory-note", Static).render())
            assert "已抽取 2 条、巩固 1 条记忆" in note

    asyncio.run(check())


def test_memory_and_remember_cli_and_tui_async_commands() -> None:
    turn_saves: list[dict[str, Any]] = []

    class _SyncGw:
        def status(self) -> dict[str, Any]:
            return {"model": "m", "mode": "lightweight", "mcp_tool_count": 0, "mcp": []}

        def sessions(self, user_id: str | None = None) -> list[dict[str, Any]]:
            return []

        def save_memory_turns(
            self, session_id: str, *, turns: int = 1, user_id: str = "default-user"
        ) -> dict[str, Any]:
            turn_saves.append({"session_id": session_id, "turns": turns, "user_id": user_id})
            return {"saved_count": 2, "turns_scanned": turns}

        def memory_stats(self, *, user_id: str | None = None) -> dict[str, Any]:
            return {"total": 4, "hot": 1, "cold": 3, "forgotten": 0, "consolidation": 1}

        def consolidate_memory(self, **kwargs: Any) -> dict[str, Any]:
            return {"encoded_count": 3, "consolidated": 2}

    assert get_registry().get("/remember") is None
    buf = StringIO()
    con = Console(file=buf, width=120)
    gw = _SyncGw()
    state: dict[str, Any] = {"user_id": "u1"}
    handle_command("/remember 记住这个偏好", con, None, state, gw)
    handle_command("/memory save 2", con, None, state, gw, session_id="sess-1")
    handle_command("/memory stats", con, None, state, gw)
    handle_command("/memory consolidate", con, None, state, gw, session_id="sess-1")
    out = buf.getvalue()
    assert turn_saves == [{"session_id": "sess-1", "turns": 2, "user_id": "u1"}]
    assert "Unknown command" in out
    assert "全部 4" in out and "热 1" in out and "冷 3" in out
    assert "新增 3 条，巩固 2 次，降冷 0 条" in out

    # TUI async routing & /memory consolidate cancellation
    assert EngramTUI._is_async_gateway_command("/remember hello") is False
    assert EngramTUI._is_async_gateway_command("/memory save") is True
    assert EngramTUI._is_async_gateway_command("/memory save 3") is True
    assert EngramTUI._is_async_gateway_command("/memory consolidate") is True
    assert EngramTUI._is_async_gateway_command("/memory stats") is True
    assert EngramTUI._is_async_gateway_command("/memory") is False

    class _AsyncMemGw:
        def __init__(self, gate: asyncio.Event) -> None:
            self._gate = gate
            self.calls = 0

        async def consolidate_memory(self, **kwargs: Any) -> dict[str, Any]:
            self.calls += 1
            await self._gate.wait()
            return {"encoded_count": 1, "consolidated": 1}

        async def aclose(self) -> None:
            return None

    async def check_tui() -> None:
        gate = asyncio.Event()
        async_gw = _AsyncMemGw(gate)
        app = EngramTUI(gateway_client=_SyncGw(), async_gateway_client=async_gw)
        async with app.run_test(size=(100, 32)) as pilot:
            await pilot.pause(0.1)
            app._enter_conversation_mode()
            conv_inp = app.query_one("#conv-input", ConversationInput)
            await app.on_conversation_input_submitted(
                ConversationInput.Submitted(conv_inp, "/memory consolidate")
            )
            assert await _wait_until(lambda: async_gw.calls == 1)
            await pilot.press("escape")
            await pilot.pause()
            assert app._active_task_kind is None
            gate.set()

    asyncio.run(check_tui())


# ---------------------------------------------------------------------------
# B3: Live Round X/Y Display in TUI
# ---------------------------------------------------------------------------


def test_tui_live_round_progress_display() -> None:
    observed_status: list[str] = []
    observed_exec: list[str] = []

    class _QuietGw:
        def status(self) -> dict[str, Any]:
            return {
                "model": "m",
                "mode": "expert",
                "mcp_tool_count": 0,
                "mcp": [],
                "default_max_loop_steps": 12,
            }

        def sessions(self, user_id: str | None = None) -> list[dict[str, Any]]:
            return []

    class _RoundAsyncGw:
        def __init__(self, gate_r2: asyncio.Event, gate_done: asyncio.Event) -> None:
            self._gate_r2 = gate_r2
            self._gate_done = gate_done

        async def create_session(self, **kwargs: Any) -> dict[str, Any]:
            return {"session_id": "sess-r", "thread_id": "thread-r"}

        async def stream_execution(self, session_id: str, **kwargs: Any):
            yield SSEFrame(event="run_started", data={"run_id": "run-r", "max_loop_steps": 8})
            yield SSEFrame(event="round_start", data={"round": 2, "max_rounds": 8})
            yield SSEFrame(
                event="tool_start",
                data={"tool_name": "web_search", "tool_args": {"query": "test"}},
            )
            await self._gate_r2.wait()
            yield SSEFrame(
                event="tool_end",
                data={"tool_name": "web_search", "tool_result": "ok"},
            )
            await self._gate_done.wait()
            yield SSEFrame(event="answer", data={"content": "done answer"})
            yield SSEFrame(event="done", data={})

        async def aclose(self) -> None:
            return None

    async def check() -> None:
        gate_r2 = asyncio.Event()
        gate_done = asyncio.Event()
        app = EngramTUI(
            gateway_client=_QuietGw(),
            async_gateway_client=_RoundAsyncGw(gate_r2, gate_done),
        )
        async with app.run_test(size=(110, 32)) as pilot:
            await pilot.pause(0.1)
            app._enter_conversation_mode()
            conv_inp = app.query_one("#conv-input", ConversationInput)
            await app.on_conversation_input_submitted(
                ConversationInput.Submitted(conv_inp, "research rounds")
            )
            assert await _wait_until(
                lambda: app.cli_state["current_round"] == 2 and app.cli_state["max_rounds"] == 8
            )
            sb_text = str(app.query_one(StatusBar).render().columns[0])
            observed_status.append(app.cli_state["_running_label"])
            exec_text = str(app.query_one("#exec-panel", Static).render())
            observed_exec.append(exec_text)
            assert sb_text  # StatusBar renderable populated
            assert "Round 2/8" in observed_status[0]
            assert "Round 2/8" in exec_text and "web_search" in exec_text

            gate_r2.set()
            await pilot.pause(0.05)
            gate_done.set()
            assert await _wait_until(lambda: app._active_task_kind is None)
            assert app.cli_state["current_round"] == 0
            assert app.cli_state["max_rounds"] == 0

    asyncio.run(check())


# ---------------------------------------------------------------------------
# B4: /report compact summary card, --full, /expand
# ---------------------------------------------------------------------------


def test_tui_report_compact_card_expand_and_full() -> None:
    report_md = (
        "# AI 架构报告\n\n"
        "## 关键发现\n"
        "- 发现一：异步网关稳定\n"
        "- 发现二：分层记忆降延迟\n\n"
        "## 结论\n"
        "全部验证通过。https://example.com/a\n"
    )

    class _SyncGw:
        def status(self) -> dict[str, Any]:
            return {"model": "m", "mode": "lightweight", "mcp_tool_count": 0, "mcp": []}

        def sessions(self, user_id: str | None = None) -> list[dict[str, Any]]:
            return []

    class _ReportAsyncGw:
        async def create_session(self, **kwargs: Any) -> dict[str, Any]:
            return {"session_id": "sess-rep", "thread_id": "thread-rep"}

        async def generate_report(self, session_id: str, *, topic: str | None = None) -> dict[str, Any]:
            # 故意省略 summary_bullets/sections 测 extract_report_summary 回退
            return {
                "session_id": session_id,
                "final_report": report_md,
                "artifact_path": "/tmp/final_report.md",
            }

        async def aclose(self) -> None:
            return None

    async def check() -> None:
        app = EngramTUI(gateway_client=_SyncGw(), async_gateway_client=_ReportAsyncGw())
        async with app.run_test(size=(110, 35)) as pilot:
            await pilot.pause(0.1)
            app._enter_conversation_mode()
            conv = app.query_one(ConversationLog)
            conv_inp = app.query_one("#conv-input", ConversationInput)

            # 1) 默认 /report 输出紧凑摘要卡片，不直接展开全文
            await app.on_conversation_input_submitted(
                ConversationInput.Submitted(conv_inp, "/report 架构")
            )
            assert await _wait_until(lambda: app._active_task_kind is None and any(
                "Report generated" in line.text for line in conv.lines
            ))
            rendered = "\n".join(line.text for line in conv.lines)
            assert "AI 架构报告" in rendered
            assert "发现一：异步网关稳定" in rendered
            assert "按 Ctrl+E 或输入 /report --full 查看完整报告" in rendered
            assert app.cli_state["_last_report_unexpanded"] is True

            # 2) Ctrl+E 打开 ExpandDrawer 自动选中 Report 并清掉未展开标记
            drawer = app.query_one("#expand-drawer", ExpandDrawer)
            await pilot.press("ctrl+e")
            await pilot.pause(0.05)
            assert drawer.is_open is True
            assert drawer.active_tab == "report"
            assert app.cli_state["_last_report_unexpanded"] is False
            drawer_log = drawer.query_one("#expand-drawer-log", RichLog)
            drawer_rendered = "\n".join(line.text for line in drawer_log.lines)
            assert "全部验证通过" in drawer_rendered

            # 3) 再次 Ctrl+E 收起抽屉；/expand 命令已彻底移除
            await pilot.press("ctrl+e")
            await pilot.pause(0.05)
            assert drawer.is_open is False
            await app.on_conversation_input_submitted(
                ConversationInput.Submitted(conv_inp, "/expand")
            )
            await pilot.pause(0.05)
            assert any("Unknown command: /expand" in line.text for line in conv.lines)

            # 4) /report --full 直接输出全文
            conv.clear()
            await app.on_conversation_input_submitted(
                ConversationInput.Submitted(conv_inp, "/report --full 架构")
            )
            assert await _wait_until(lambda: app._active_task_kind is None and any(
                "Report generated" in line.text for line in conv.lines
            ))
            assert app.cli_state["_last_report_unexpanded"] is False
            rendered_full = "\n".join(line.text for line in conv.lines)
            assert "全部验证通过" in rendered_full
            assert "按 Ctrl+E 或输入 /report --full 查看完整报告" not in rendered_full

    asyncio.run(check())


def test_cli_main_report_summary_card_and_expand() -> None:
    report_md = "# CLI 报告\n\n## 摘要\n- 要点 A\n\n完整正文段。\n"

    class _SyncStub:
        def __init__(self, _url: str, token: str | None = None) -> None:
            pass

        def close(self) -> None:
            return None

    class _AsyncStub:
        def __init__(self, _url: str, token: str | None = None) -> None:
            pass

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
            return {"session_id": "cli-s", "thread_id": "cli-t"}

        async def generate_report(self, session_id: str, *, topic: str | None = None) -> dict[str, Any]:
            return {
                "title": "CLI 报告",
                "summary_bullets": ["要点 A"],
                "sections": ["摘要"],
                "char_count": len(report_md),
                "source_count": 2,
                "final_report": report_md,
                "artifact_path": "/tmp/cli_report.md",
            }

        async def aclose(self) -> None:
            return None

    async def check() -> None:
        assert get_registry().get("/expand") is None
        buf = StringIO()
        con = Console(file=buf, width=100, force_terminal=False)
        inputs = iter(["/report", "/report --full", "/exit"])

        async def _next() -> str:
            return next(inputs)

        rc = await _run_chat_async(
            gateway_url="http://127.0.0.1:1",
            gateway_token=None,
            provider=None,
            model=None,
            client_factory=_SyncStub,
            async_client_factory=_AsyncStub,
            input_fn=_next,
            console=con,
        )
        assert rc == 0
        out = buf.getvalue()
        assert "按 Ctrl+E 或输入 /report --full 查看完整报告" in out
        assert "要点 A" in out
        assert "完整正文段" in out

    asyncio.run(check())


# ---------------------------------------------------------------------------
# B5: /skill info Chinese tables/cards & TUI ANSI preservation
# ---------------------------------------------------------------------------


def test_skill_info_chinese_tables_and_tui_ansi_preservation() -> None:
    class _SkillInfoGw:
        def status(self) -> dict[str, Any]:
            return {"model": "m", "mode": "lightweight", "mcp_tool_count": 0, "mcp": []}

        def sessions(self, user_id: str | None = None) -> list[dict[str, Any]]:
            return []

        def list_skills_info(self) -> dict[str, Any]:
            return {
                "enabled": True,
                "items": [
                    {
                        "skill_name": "alpha",
                        "origin": "builtin",
                        "window_selections": 8,
                        "effective_rate": 0.75,
                        "applied_rate": 0.88,
                        "trend": "improving",
                        "description": "深度搜索",
                    },
                    {
                        "skill_name": "beta",
                        "origin": "captured",
                        "window_selections": 2,
                        "effective_rate": 0.5,
                        "applied_rate": 0.5,
                        "trend": "insufficient_data",
                        "description": "数据校验",
                    },
                ],
            }

        def get_skill_info(self, name: str) -> dict[str, Any]:
            return {
                "skill_name": name,
                "description": "详尽验证",
                "origin": "builtin",
                "generation": 2,
                "allowed_tools": ["web_search"],
                "enabled": True,
                "window_selections": 10,
                "effective_rate": 0.8,
                "applied_rate": 0.9,
                "completion_rate": 0.85,
                "fallback_rate": 0.1,
                "trend": "stable",
                "advice": "运行良好",
                "recent_evolutions": [
                    {
                        "gate_decision": "accept",
                        "evolution_type": "FIX",
                        "trigger": "METRIC",
                        "eval_score": 0.91,
                        "timestamp": "2026-07-21T09:30:00Z",
                    }
                ],
                "recent_evals": [
                    {
                        "skill_applied": True,
                        "task_id": "task-9",
                        "timestamp": "2026-07-21T10:15:00Z",
                        "deviation_note": "",
                    }
                ],
            }

    buf = StringIO()
    con = Console(file=buf, width=120, force_terminal=False)
    gw = _SkillInfoGw()
    handle_command("/skill info", con, None, {}, gw)
    handle_command("/skill info alpha", con, None, {}, gw)
    out = buf.getvalue()
    assert "Skill 健康概览" in out
    assert "↑ 提升" in out and "○ 样本不足" in out
    assert "基本信息 · alpha" in out
    assert "健康指标" in out
    assert "— 稳定" in out
    assert "2026-07-21 09:30" in out
    assert "2026-07-21 10:15" in out
    assert "已应用" in out

    # TUI 端：Text.from_ansi 保留富文本样式且不在行文本泄漏原始转义序列
    async def check_tui_ansi() -> None:
        app = EngramTUI(gateway_client=gw)
        async with app.run_test(size=(120, 35)) as pilot:
            await pilot.pause(0.1)
            app._enter_conversation_mode()
            conv_inp = app.query_one("#conv-input", ConversationInput)
            await app.on_conversation_input_submitted(
                ConversationInput.Submitted(conv_inp, "/skill info")
            )
            conv = app.query_one(ConversationLog)
            assert await _wait_until(
                lambda: any("alpha" in line.text for line in conv.lines)
            )
            rendered = "\n".join(line.text for line in conv.lines)
            assert "Skill 健康概览" in rendered
            assert "\x1b[" not in rendered

    asyncio.run(check_tui_ansi())
