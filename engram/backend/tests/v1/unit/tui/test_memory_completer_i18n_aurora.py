"""Batch 2 comprehensive regression suite:
- /remember removed & /memory save [n] async TUI flow + validation + Esc cancel
- Per-command completion isolation + scrollable SuggestionPopup across >8 commands
- /lang en|zh + SettingsScreen language hot-refresh TUI & persist .env + /skill bilingual descriptions & advice
- Industrial Brutalism: render_logo() stencil + compact <78 fallback, SpecHeader, SidePanel, sharp borders, zero Aurora
"""

from __future__ import annotations

import asyncio
import importlib.util
import time
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console
from textual.widgets import Select, Static

from engram.backend.app.cli.banner import _ACCENT_COLOR, _LETTER_COLOR, _SHADOW_COLOR, render_logo
from engram.backend.app.cli.command_completer import completion_candidates
from engram.backend.app.cli.commands import get_registry, handle_command
from engram.backend.app.i18n import (
    _BUILTIN_SKILL_DESCRIPTIONS_EN,
    _SKILL_ADVICE_EN,
    get_locale,
    localize_skill_advice,
    localize_skill_description,
    set_locale,
    t,
)
from engram.backend.app.tui.app import ConversationInput, EngramTUI
from engram.backend.app.tui.settings_screen import SettingsScreen
from engram.backend.app.tui.side_panel import SidePanel
from engram.backend.app.tui.spec_header import SpecHeader
from engram.backend.app.tui.status_bar import StatusBar
from engram.backend.app.tui.suggestion_popup import SuggestionPopup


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


# ---------------------------------------------------------------------------
# 1. /remember removed & /memory save [n] async TUI flow
# ---------------------------------------------------------------------------


def test_tui_memory_save_turns_async_validation_and_cancel() -> None:
    assert get_registry().get("/remember") is None
    assert EngramTUI._is_async_gateway_command("/remember hello") is False
    assert EngramTUI._is_async_gateway_command("/memory save") is True
    assert EngramTUI._is_async_gateway_command("/memory save 3") is True
    assert EngramTUI._is_async_gateway_command("/memory consolidate") is True
    assert EngramTUI._is_async_gateway_command("/memory stats") is True
    assert EngramTUI._is_async_gateway_command("/memory") is False

    class _SyncGw:
        def status(self) -> dict[str, Any]:
            return {"model": "m", "mode": "lightweight", "mcp_tool_count": 0, "mcp": []}

        def sessions(self, user_id: str | None = None) -> list[dict[str, Any]]:
            return []

    class _AsyncSaveGw:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []
            self.gate: asyncio.Event | None = None

        async def save_memory_turns(
            self,
            session_id: str,
            *,
            turns: int = 1,
            user_id: str = "default-user",
        ) -> dict[str, Any]:
            self.calls.append({"session_id": session_id, "turns": turns, "user_id": user_id})
            if self.gate is not None:
                await self.gate.wait()
            return {"saved_count": 2, "turns_scanned": turns}

        async def aclose(self) -> None:
            return None

    async def check() -> None:
        async_gw = _AsyncSaveGw()
        app = EngramTUI(
            gateway_client=_SyncGw(),
            async_gateway_client=async_gw,
            user_id="alice",
        )
        async with app.run_test(size=(110, 34)) as pilot:
            await pilot.pause(0.1)
            app._enter_conversation_mode()
            conv_inp = app.query_one("#conv-input", ConversationInput)
            conv = app.query_one("ConversationLog")

            # Missing session_id -> friendly hint, no POST
            await app.on_conversation_input_submitted(
                ConversationInput.Submitted(conv_inp, "/memory save")
            )
            assert await _wait_until(
                lambda: app._active_task_kind is None
                and t("memory.no_session") in "\n".join(line.text for line in conv.lines)
            )
            assert async_gw.calls == []

            # Invalid arg -> usage hint, no POST
            app._gateway_session_id = "sess-mem-1"
            await app.on_conversation_input_submitted(
                ConversationInput.Submitted(conv_inp, "/memory save 0")
            )
            await app.on_conversation_input_submitted(
                ConversationInput.Submitted(conv_inp, "/memory save bad")
            )
            assert await _wait_until(
                lambda: app._active_task_kind is None
                and t("usage./memory.save") in "\n".join(line.text for line in conv.lines)
            )
            assert async_gw.calls == []

            # Valid /memory save (default 1) & /memory save 3
            await app.on_conversation_input_submitted(
                ConversationInput.Submitted(conv_inp, "/memory save")
            )
            assert await _wait_until(lambda: len(async_gw.calls) == 1 and app._active_task_kind is None)
            await app.on_conversation_input_submitted(
                ConversationInput.Submitted(conv_inp, "/memory save 3")
            )
            assert await _wait_until(lambda: len(async_gw.calls) == 2 and app._active_task_kind is None)
            assert async_gw.calls == [
                {"session_id": "sess-mem-1", "turns": 1, "user_id": "alice"},
                {"session_id": "sess-mem-1", "turns": 3, "user_id": "alice"},
            ]

            # Esc cancels in-flight /memory save
            async_gw.gate = asyncio.Event()
            await app.on_conversation_input_submitted(
                ConversationInput.Submitted(conv_inp, "/memory save 2")
            )
            assert await _wait_until(lambda: len(async_gw.calls) == 3 and app._active_task_kind == "command")
            await pilot.press("escape")
            await pilot.pause()
            assert app._active_task_kind is None
            async_gw.gate.set()

    asyncio.run(check())


# ---------------------------------------------------------------------------
# 2. Per-command completion isolation & scrollable SuggestionPopup (>8 cmds)
# ---------------------------------------------------------------------------


def test_per_command_completion_isolation_and_scrollable_popup() -> None:
    reg = get_registry()
    all_cmds = [c.text for c in completion_candidates("/", reg, limit=50, expert_mode=False)]
    assert len(all_cmds) > SuggestionPopup.WINDOW_SIZE
    assert "/remember" not in all_cmds
    assert "/subagent" not in all_cmds
    assert "/pi" not in all_cmds
    assert "/lang" in all_cmds
    expert_cmds = [c.text for c in completion_candidates("/", reg, limit=50, expert_mode=True)]
    assert "/subagent" in expert_cmds
    assert "/pi" in expert_cmds

    assert [c.text for c in completion_candidates("/memory ", reg)] == [
        "save", "consolidate", "stats", "recall",
    ]
    assert [c.text for c in completion_candidates("/memory save ", reg)] == ["[n]"]
    assert [c.text for c in completion_candidates("/mcp ", reg)] == ["list", "reload"]
    assert [c.text for c in completion_candidates("/lang ", reg)] == ["zh", "en"]
    assert [c.text for c in completion_candidates("/report ", reg)] == ["--full", "[topic]"]
    help_cands = completion_candidates("/help ", reg)
    assert len(help_cands) == 1 and help_cands[0].text == "/help" and help_cands[0].insertable is False

    # Scrollable SuggestionPopup in live EngramTUI across all >8 commands
    class _QuietGw:
        def status(self) -> dict[str, Any]:
            return {"model": "m", "mode": "lightweight", "mcp_tool_count": 0, "mcp": []}

        def sessions(self, user_id: str | None = None) -> list[dict[str, Any]]:
            return []

    async def check_scroll() -> None:
        app = EngramTUI(gateway_client=_QuietGw())
        async with app.run_test(size=(110, 34)) as pilot:
            await pilot.pause(0.1)
            inp = app.query_one("#welcome-input", ConversationInput)
            popup = app.query_one("#welcome-completion", SuggestionPopup)
            inp.focus()

            await pilot.press("/")
            await pilot.pause()
            assert popup.visible
            assert len(popup._items) == len(all_cmds)
            assert popup._scroll_offset == 0
            assert f"1/{len(all_cmds)}" in popup.render().plain

            # Navigate down past WINDOW_SIZE=8 -> scroll window advances
            for _ in range(SuggestionPopup.WINDOW_SIZE + 2):
                await pilot.press("down")
            await pilot.pause()
            assert popup._index == SuggestionPopup.WINDOW_SIZE + 2
            assert popup._scroll_offset == 3
            rendered_down = popup.render().plain
            assert f"{SuggestionPopup.WINDOW_SIZE + 3}/{len(all_cmds)}" in rendered_down
            assert popup.selected == all_cmds[SuggestionPopup.WINDOW_SIZE + 2]

            # Navigate back up -> scroll window moves back
            for _ in range(SuggestionPopup.WINDOW_SIZE + 2):
                await pilot.press("up")
            await pilot.pause()
            assert popup._index == 0
            assert popup._scroll_offset == 0
            assert popup.selected == all_cmds[0]

    asyncio.run(check_scroll())


# ---------------------------------------------------------------------------
# 3. /lang & SettingsScreen language hot-reload + Industrial Brutalism widgets
# ---------------------------------------------------------------------------


def test_lang_command_and_settings_hot_reload_and_brutalist_ui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_locale("zh")
    env_file = tmp_path / ".env"
    monkeypatch.setattr("engram.backend.app.cli.commands.Path.exists", lambda self: False)

    class _SyncGw:
        def status(self) -> dict[str, Any]:
            return {
                "model": "deepseek-chat",
                "provider": "deepseek",
                "mode": "lightweight",
                "mcp_tool_count": 2,
                "mcp": [{"name": "srv", "transport": "http", "tool_count": 2, "health_state": "healthy"}],
                "context_window": 128000,
            }

        def sessions(self, user_id: str | None = None) -> list[dict[str, Any]]:
            return []

    async def check() -> None:
        app = EngramTUI(gateway_client=_SyncGw())
        async with app.run_test(size=(170, 40)) as pilot:
            await pilot.pause(0.15)
            app._enter_conversation_mode()
            await pilot.pause(0.05)

            # Zero AuroraRibbon anywhere in TUI
            assert importlib.util.find_spec("engram.backend.app.tui.aurora_widgets") is None
            assert list(app.query("#welcome-aurora").results()) == []
            assert list(app.query("#conv-aurora").results()) == []

            # Switch zh -> en via /lang en
            app._handle_command("/lang en")
            await pilot.pause(0.05)
            assert get_locale() == "en"
            assert "Ask anything" in app.query_one("#welcome-input", ConversationInput).placeholder
            assert "2 MCP tools" in str(app.query_one("#tip", Static).render())

            con = Console(width=120, record=True)
            con.print(app.query_one("#conv-header", SpecHeader).render())
            header_out = con.export_text()
            assert "[EN]" in header_out
            assert "[ONLINE]" in header_out
            assert "[DEFAULT]" in header_out
            assert "◈ ENGRAM" not in header_out

            con_sb = Console(width=120, record=True)
            con_sb.print(app.query_one(StatusBar).render())
            assert "[/help]" in con_sb.export_text()

            con_side = Console(width=100, record=True)
            con_side.print(app.query_one(SidePanel)._Static__content)
            side_out = con_side.export_text()
            assert "01 // GATEWAY" in side_out
            assert "[" in side_out and "░" in side_out

            # Switch en -> zh via /lang zh
            app._handle_command("/lang zh")
            await pilot.pause(0.05)
            assert get_locale() == "zh"
            assert "输入任何问题" in app.query_one("#welcome-input", ConversationInput).placeholder
            assert "2 个 MCP 工具" in str(app.query_one("#tip", Static).render())

            # SettingsScreen: switch ENGRAM_LOCALE=en (no #toggle-aurora-motion) -> save -> hot-reload
            saved_callbacks: list[bool] = []
            screen = SettingsScreen(env_file)
            app.push_screen(
                screen,
                lambda saved: (saved_callbacks.append(bool(saved)), app.refresh_locale_ui() if saved else None),
            )
            await pilot.pause(0.1)
            assert list(screen.query("#toggle-aurora-motion").results()) == []
            screen.query_one("#locale-select", Select).value = "en"
            screen._do_save()
            await pilot.pause(0.1)

            assert saved_callbacks == [True]
            assert get_locale() == "en"
            assert "Ask anything" in app.query_one("#welcome-input", ConversationInput).placeholder

    asyncio.run(check())
    saved_env = env_file.read_text(encoding="utf-8")
    assert "ENGRAM_LOCALE=en" in saved_env
    assert "ENGRAM_REDUCED_MOTION" not in saved_env


# ---------------------------------------------------------------------------
# 4. Banner stencil + sharp CSS + responsive resize logo
# ---------------------------------------------------------------------------


def test_logo_stencil_and_responsive_tui_resize() -> None:
    assert _LETTER_COLOR == "#F2F2EE"
    assert _SHADOW_COLOR == "#3A3F47"
    assert _ACCENT_COLOR == "#EA580C"

    full = render_logo(compact=False)
    compact = render_logo(compact=True)
    assert full.plain.count("\n") == 5
    assert compact.plain.count("\n") == 5
    assert "█" in full.plain and "░" in full.plain
    assert max(len(line) for line in compact.plain.splitlines()) < 50
    assert max(len(line) for line in full.plain.splitlines()) > 55

    class _SyncGw:
        def status(self) -> dict[str, Any]:
            return {"model": "m", "mode": "lightweight", "mcp_tool_count": 0, "mcp": []}

        def sessions(self, user_id: str | None = None) -> list[dict[str, Any]]:
            return []

    async def check_responsive() -> None:
        app = EngramTUI(gateway_client=_SyncGw())
        async with app.run_test(size=(68, 30)) as pilot:
            await pilot.pause(0.1)
            logo_widget = app.query_one("#logo", Static)
            narrow_text = str(logo_widget.render())
            assert max(len(line) for line in narrow_text.splitlines()) < 50

            app._apply_responsive(110)
            await pilot.pause()
            wide_text = str(logo_widget.render())
            assert max(len(line) for line in wide_text.splitlines()) > 55

    asyncio.run(check_responsive())


# ---------------------------------------------------------------------------
# 5. Bilingual /skill descriptions & diagnostic advice (/lang en vs zh)
# ---------------------------------------------------------------------------


def test_skill_bilingual_descriptions_and_advice(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("engram.backend.app.cli.commands.Path.exists", lambda self: False)

    assert len(_BUILTIN_SKILL_DESCRIPTIONS_EN) == 12
    assert len(_SKILL_ADVICE_EN) == 7

    class _SkillGw:
        def list_skills(self, q: str | None = None) -> dict[str, Any]:
            skills = [
                {"name": "systematic-debugging", "description": "四阶段根因调试：先理解再修复"},
                {"name": "my-custom-skill", "description": "用户自定义技能描述"},
            ]
            if q:
                skills = [s for s in skills if q in s["name"] or q in s["description"]]
            return {"enabled": True, "skills": skills}

        def list_skills_info(self) -> dict[str, Any]:
            return {
                "enabled": True,
                "items": [
                    {
                        "skill_name": "test-driven-development",
                        "origin": "builtin",
                        "window_selections": 5,
                        "effective_rate": 0.8,
                        "applied_rate": 1.0,
                        "trend": "improving",
                        "description": "测试驱动开发中文原描述",
                    },
                    {
                        "skill_name": "custom-one",
                        "origin": "captured",
                        "window_selections": 3,
                        "effective_rate": 0.67,
                        "applied_rate": 0.67,
                        "trend": "stable",
                        "description": "自定义说明保留",
                    },
                ],
            }

        def get_skill_info(self, name: str) -> dict[str, Any]:
            return {
                "skill_name": name,
                "description": "中文核心描述",
                "origin": "builtin" if name == "plan" else "captured",
                "generation": 1,
                "allowed_tools": [],
                "enabled": True,
                "window_selections": 4,
                "effective_rate": 0.5,
                "applied_rate": 0.5,
                "completion_rate": 0.5,
                "fallback_rate": 0.5,
                "trend": "declining",
                "advice": "fallback_rate 高，skill 触发条件可能有问题；趋势退化，建议 GitRatchet 回滚或进化修复",
                "recent_evolutions": [],
                "recent_evals": [],
            }

    gw = _SkillGw()
    state: dict[str, Any] = {}

    # zh preserves raw descriptions & advice
    set_locale("zh")
    assert localize_skill_description("plan", "中文规划") == "中文规划"
    assert localize_skill_advice("健康状态正常") == "健康状态正常"

    buf_zh = StringIO()
    con_zh = Console(file=buf_zh, width=120, force_terminal=False)
    handle_command("/skill list", con_zh, None, state, gw)
    handle_command("/skill info plan", con_zh, None, state, gw)
    out_zh = buf_zh.getvalue()
    assert "四阶段根因调试：先理解再修复" in out_zh
    assert "用户自定义技能描述" in out_zh
    assert "fallback_rate 高，skill 触发条件可能有问题" in out_zh

    # /lang en switches builtin descriptions & advice to English, keeps custom skill intact
    buf_en = StringIO()
    con_en = Console(file=buf_en, width=220, force_terminal=False)
    handle_command("/lang en", con_en, None, state, gw)
    handle_command("/skill list", con_en, None, state, gw)
    handle_command("/skill list systematic", con_en, None, state, gw)
    handle_command("/skill info", con_en, None, state, gw)
    handle_command("/skill info plan", con_en, None, state, gw)
    out_en = " ".join(buf_en.getvalue().split())
    assert "Four-phase root-cause debugging: understand before fixing." in out_en
    assert "用户自定义技能描述" in out_en
    assert "TDD: strict red-green-refactor workflow, tests" in out_en
    assert "自定义说明保留" in out_en
    assert "Planning mode: produce a Markdown plan without executing." in out_en
    assert "High fallback_rate; check skill trigger conditions" in out_en
    assert "Degrading trend; consider GitRatchet rollback or evolution fix" in out_en
    assert "fallback_rate 高" not in out_en
