"""commands.py / 命令测试（Gateway-First）：/expert /default /report /rounds /effort /window /skill。"""

from __future__ import annotations

from io import StringIO
from typing import Any

from rich.console import Console

from engram.backend.app.cli.commands import get_registry, handle_command
from engram.backend.app.i18n import get_locale, set_locale


def _make_console() -> Console:
    return Console(file=StringIO(), width=120)


def _console_out(console: Console) -> str:
    return str(getattr(console.file, "getvalue")())


def _make_state() -> dict[str, Any]:
    return {"pending_expert_mode": None, "pending_report": None}


class _FakeSkillGateway:
    def __init__(self, skills: list[dict[str, Any]] | None = None, *, enabled: bool = True) -> None:
        self._skills = skills or []
        self._enabled = enabled

    def list_skills(self, q: str | None = None) -> dict[str, Any]:
        if not self._enabled:
            return {"enabled": False, "skills": []}
        if not q:
            return {"enabled": True, "skills": list(self._skills)}
        ql = q.lower()
        return {
            "enabled": True,
            "skills": [
                s
                for s in self._skills
                if ql in s["name"].lower() or ql in (s.get("description") or "").lower()
            ],
        }


def test_expert_sets_pending_true() -> None:
    state = _make_state()
    handle_command("/expert", _make_console(), None, state, None)
    assert state["pending_expert_mode"] is True


def test_default_sets_pending_false() -> None:
    state = _make_state()
    handle_command("/default", _make_console(), None, state, None)
    assert state["pending_expert_mode"] is False


def test_report_no_topic_sets_pending_empty_string() -> None:
    state = _make_state()
    handle_command("/report", _make_console(), None, state, None)
    assert state["pending_report"] == {"topic": "", "full": False}


def test_report_with_topic_sets_pending_topic() -> None:
    state = _make_state()
    handle_command("/report 天气调研", _make_console(), None, state, None)
    assert state["pending_report"] == {"topic": "天气调研", "full": False}


def test_report_with_full_flag() -> None:
    state = _make_state()
    handle_command("/report --full 天气调研", _make_console(), None, state, None)
    assert state["pending_report"] == {"topic": "天气调研", "full": True}


def test_help_does_not_set_pending() -> None:
    state = _make_state()
    handle_command("/help", _make_console(), None, state, None)
    assert state["pending_expert_mode"] is None
    assert state["pending_report"] is None


def test_exit_removed() -> None:
    state = _make_state()
    assert handle_command("/exit", _make_console(), None, state, None) is False


def test_quit_alias_removed() -> None:
    state = _make_state()
    assert handle_command("/quit", _make_console(), None, state, None) is False


def test_clear_removed() -> None:
    state = _make_state()
    assert handle_command("/clear", _make_console(), None, state, None) is False


def test_guide_sets_pending() -> None:
    state = _make_state()
    handle_command("/guide", _make_console(), None, state, None)
    assert state["pending_guide"] is True


def test_guide_remote_gateway_warns_local_only() -> None:
    console = _make_console()
    state = _make_state()
    handle_command("/guide", console, None, state, None, is_remote_gateway=True)
    assert state["pending_guide"] is True
    assert "本机 .env" in _console_out(console)


def test_unknown_command_returns_false() -> None:
    state = _make_state()
    assert handle_command("/unknown", _make_console(), None, state, None) is False


def _knob_state() -> dict[str, Any]:
    return {"max_loop_steps": None, "reasoning_effort": None, "context_window": None}


def test_rounds_sets_and_validates() -> None:
    state = _knob_state()
    handle_command("/rounds 10", _make_console(), None, state, None)
    assert state["max_loop_steps"] == 10
    handle_command("/rounds 0", _make_console(), None, state, None)
    assert state["max_loop_steps"] == 10
    handle_command("/rounds abc", _make_console(), None, state, None)
    assert state["max_loop_steps"] == 10


def test_rounds_off_clears() -> None:
    state = _knob_state()
    state["max_loop_steps"] = 7
    handle_command("/rounds off", _make_console(), None, state, None)
    assert state["max_loop_steps"] is None


def test_effort_sets_and_clears() -> None:
    state = _knob_state()
    handle_command("/effort medium", _make_console(), None, state, None)
    assert state["reasoning_effort"] == "medium"
    handle_command("/effort extreme", _make_console(), None, state, None)
    assert state["reasoning_effort"] == "medium"
    handle_command("/effort off", _make_console(), None, state, None)
    assert state["reasoning_effort"] is None


def test_window_sets_and_clears() -> None:
    state = _knob_state()
    handle_command("/window 32000", _make_console(), None, state, None)
    assert state["context_window"] == 32_000
    handle_command("/window 999", _make_console(), None, state, None)
    assert state["context_window"] == 32_000
    handle_command("/window off", _make_console(), None, state, None)
    assert state["context_window"] is None


def test_skill_activate_unknown_reports_not_found() -> None:
    console = _make_console()
    state: dict[str, Any] = {"skill_override": []}
    handle_command("/skill nosuch", console, None, state, _FakeSkillGateway([]))
    out = _console_out(console)
    assert "not found" in out.lower()
    assert "activated" not in out
    assert state["skill_override"] == []


def test_skill_activate_ignores_legacy_enabled_flag() -> None:
    console = _make_console()
    state: dict[str, Any] = {"skill_override": []}
    gw = _FakeSkillGateway([{"name": "boot", "description": "boot skill"}])
    handle_command("/skill boot", console, None, state, gw)
    out = _console_out(console)
    assert "activated" in out
    assert state["skill_override"] == ["boot"]


def test_skill_activate_enabled_sets_override() -> None:
    console = _make_console()
    state: dict[str, Any] = {"skill_override": []}
    gw = _FakeSkillGateway([{"name": "boot", "description": "boot skill"}])
    handle_command("/skill boot", console, None, state, gw)
    out = _console_out(console)
    assert "activated" in out
    assert state["skill_override"] == ["boot"]


def test_skill_bare_subcommand_noargs_returns_usage() -> None:
    console = _make_console()
    state: dict[str, Any] = {"skill_override": []}
    handle_command("/skill search", console, None, state, _FakeSkillGateway([]))
    out = _console_out(console)
    assert "Usage" in out
    assert "activated" not in out
    assert state["skill_override"] == []


def test_skill_list_query_filters_skills() -> None:
    console = _make_console()
    state: dict[str, Any] = {"skill_override": []}
    gw = _FakeSkillGateway([
        {"name": "frontend-design", "description": "ui design"},
        {"name": "arxiv-paper", "description": "research papers"},
    ])
    handle_command("/skill list frontend", console, None, state, gw)
    out = _console_out(console)
    assert "frontend-design" in out
    assert "ui design" in out
    assert "arxiv-paper" not in out
    assert "[active]" not in out
    assert "(enabled)" not in out


def test_skill_list_flat_without_enabled_disabled_groups() -> None:
    console = _make_console()
    state: dict[str, Any] = {"skill_override": ["on-skill"]}
    gw = _FakeSkillGateway([
        {"name": "on-skill", "description": "d1"},
        {"name": "off-skill", "description": "d2"},
    ])
    handle_command("/skill list", console, None, state, gw)
    out = _console_out(console)
    assert "已启用" not in out and "已停用" not in out
    assert "on-skill" in out and "off-skill" in out
    assert "d1" in out and "d2" in out
    assert "eff=" not in out and "sel=" not in out and "tools=" not in out
    assert "● override" in out


def test_skill_removed_install_prints_usage() -> None:
    console = _make_console()
    state: dict[str, Any] = {"skill_override": []}
    handle_command("/skill install github:foo/bar", console, None, state, _FakeSkillGateway([]))
    out = _console_out(console)
    assert "Usage" in out
    assert state["skill_override"] == []


def test_remember_removed_and_memory_save_turns() -> None:
    assert get_registry().get("/remember") is None
    calls: list[dict[str, Any]] = []

    class _MemGw:
        def save_memory_turns(self, session_id: str, *, turns: int = 1, user_id: str = "default-user"):
            calls.append({"session_id": session_id, "turns": turns, "user_id": user_id})
            return {"saved_count": 2, "turns_scanned": turns}

    con = _make_console()
    state: dict[str, Any] = {"user_id": "u-test"}
    handle_command("/remember hello", con, None, state, _MemGw())
    assert "Unknown command" in _console_out(con)
    assert calls == []

    handle_command("/memory save", con, None, state, _MemGw())
    assert calls == []

    handle_command("/memory save -1", con, None, state, _MemGw(), session_id="s1")
    handle_command("/memory save xyz", con, None, state, _MemGw(), session_id="s1")
    assert calls == []

    handle_command("/memory save", con, None, state, _MemGw(), session_id="s1")
    handle_command("/memory save 4", con, None, state, _MemGw(), session_id="s1")
    assert calls == [
        {"session_id": "s1", "turns": 1, "user_id": "u-test"},
        {"session_id": "s1", "turns": 4, "user_id": "u-test"},
    ]


def test_lang_command_switches_and_toggles(monkeypatch: Any) -> None:
    orig = get_locale()
    monkeypatch.setattr("engram.backend.app.cli.commands.Path.exists", lambda self: False)
    try:
        set_locale("zh")
        state: dict[str, Any] = {}
        con = _make_console()
        handle_command("/lang", con, None, state, None)
        assert get_locale() == "en"
        assert state["pending_locale_change"] == "en"

        handle_command("/lang zh", con, None, state, None)
        assert get_locale() == "zh"
        assert state["pending_locale_change"] == "zh"
    finally:
        set_locale(orig)
