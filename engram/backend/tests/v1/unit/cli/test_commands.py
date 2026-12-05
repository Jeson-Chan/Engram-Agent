"""commands.py / 命令测试：/expert /default /report pending 标记。"""

from io import StringIO

from rich.console import Console

from engram.backend.app.cli.commands import handle_command


def _make_console() -> Console:
    return Console(file=StringIO(), width=120)


def _make_state() -> dict:
    return {"pending_expert_mode": None, "pending_report": None}


def test_expert_sets_pending_true() -> None:
    state = _make_state()
    handle_command("/expert", _make_console(), None, state, runtime=None)
    assert state["pending_expert_mode"] is True


def test_default_sets_pending_false() -> None:
    state = _make_state()
    handle_command("/default", _make_console(), None, state, runtime=None)
    assert state["pending_expert_mode"] is False


def test_report_no_topic_sets_pending_empty_string() -> None:
    """/report 无 topic → pending_report=""（空字符串表无 topic，区别于 None 未设）。"""
    state = _make_state()
    handle_command("/report", _make_console(), None, state, runtime=None)
    assert state["pending_report"] == ""


def test_report_with_topic_sets_pending_topic() -> None:
    state = _make_state()
    handle_command("/report 天气调研", _make_console(), None, state, runtime=None)
    assert state["pending_report"] == "天气调研"


def test_help_does_not_set_pending() -> None:
    state = _make_state()
    handle_command("/help", _make_console(), None, state, runtime=None)
    assert state["pending_expert_mode"] is None
    assert state["pending_report"] is None


def test_exit_removed() -> None:
    """退出统一走 Ctrl+C（tui-command-surface）：/exit 不存在。"""
    state = _make_state()
    assert handle_command("/exit", _make_console(), None, state, runtime=None) is False


def test_quit_alias_removed() -> None:
    """`/quit` 已弃用（tui-interactive-fixes）：`/exit` 亦于 tui-command-surface 移除。"""
    state = _make_state()
    assert handle_command("/quit", _make_console(), None, state, runtime=None) is False


def test_clear_removed() -> None:
    """清屏统一走 Ctrl+L（tui-command-surface）：/clear 不存在。"""
    state = _make_state()
    assert handle_command("/clear", _make_console(), None, state, runtime=None) is False


def test_guide_sets_pending() -> None:
    """-/guide：设 pending_guide 标记（TUI 消费打开向导）。"""
    state = _make_state()
    handle_command("/guide", _make_console(), None, state, runtime=None)
    assert state["pending_guide"] is True


def test_unknown_command_returns_false() -> None:
    state = _make_state()
    assert handle_command("/unknown", _make_console(), None, state, runtime=None) is False


# ---- runtime-knobs：/rounds /effort /window ----

def _knob_state() -> dict:
    return {"max_loop_steps": None, "reasoning_effort": None, "context_window": None}


def test_rounds_sets_and_validates() -> None:
    state = _knob_state()
    handle_command("/rounds 10", _make_console(), None, state, runtime=None)
    assert state["max_loop_steps"] == 10
    handle_command("/rounds 0", _make_console(), None, state, runtime=None)
    assert state["max_loop_steps"] == 10  # 非法值不改
    handle_command("/rounds abc", _make_console(), None, state, runtime=None)
    assert state["max_loop_steps"] == 10


def test_rounds_off_clears() -> None:
    state = _knob_state()
    state["max_loop_steps"] = 7
    handle_command("/rounds off", _make_console(), None, state, runtime=None)
    assert state["max_loop_steps"] is None


def test_effort_sets_and_clears() -> None:
    state = _knob_state()
    handle_command("/effort medium", _make_console(), None, state, runtime=None)
    assert state["reasoning_effort"] == "medium"
    handle_command("/effort extreme", _make_console(), None, state, runtime=None)
    assert state["reasoning_effort"] == "medium"  # 非法档位不改
    handle_command("/effort off", _make_console(), None, state, runtime=None)
    assert state["reasoning_effort"] is None


def test_window_sets_and_clears() -> None:
    state = _knob_state()
    handle_command("/window 32000", _make_console(), None, state, runtime=None)
    assert state["context_window"] == 32_000
    handle_command("/window 999", _make_console(), None, state, runtime=None)
    assert state["context_window"] == 32_000  # 低于下限不改
    handle_command("/window off", _make_console(), None, state, runtime=None)
    assert state["context_window"] is None


# ---- /skill 激活校验 + 误伤修复 + list 分组（fix-skill-command-and-panel-polish）----

from io import StringIO as _StringIO  # noqa: E402
from types import SimpleNamespace as _NS  # noqa: E402

from rich.console import Console as _Console  # noqa: E402


def _skill_console() -> _Console:
    return _Console(file=_StringIO(), width=120)


def _skill_out(console: _Console) -> str:
    return str(console.file.getvalue())  # type: ignore[attr-defined]


def _skill_runtime(store=None, mgr=None) -> _NS:
    """store=SkillStore 形态（包成 mgr.store 供激活链）；mgr=完整 manager。

    list 分组用例传 mgr=（含 list_skills/store）——见 test_skill_list_groups_by_enabled。
    """
    skill_manager = mgr if mgr is not None else (None if store is None else _NS(store=store))
    return _NS(
        config=_NS(runtime=_NS(expert_mode=False, max_loop_steps=12, graph_node_multiplier=8)),
        thread_id="t", thread_dir=None, leader_agent=None,
        run_manager=_NS(), skill_manager=skill_manager, mcp_manager=None,
    )


def _fake_store(records: dict) -> _NS:
    """records: name -> (skill_id, enabled)。get_active 按名字返回。"""

    class _Rec(_NS):
        pass

    def get_active(name):
        if name not in records:
            return None
        sid, enabled = records[name]
        return _Rec(skill_id=sid, name=name, enabled=enabled)

    return _NS(get_active=get_active, set_enabled=lambda sid, e: True, list_active=lambda: [])


def test_skill_activate_unknown_reports_not_found() -> None:
    console = _skill_console()
    state = {"skill_override": []}
    handle_command("/skill nosuch", console, None, state, _skill_runtime(_fake_store({})))
    out = _skill_out(console)
    assert "not found" in out.lower() or "not found" in out
    assert "activated" not in out
    assert state["skill_override"] == []


def test_skill_activate_ignores_legacy_enabled_flag() -> None:
    console = _skill_console()
    state = {"skill_override": []}
    store = _fake_store({"boot": ("id-1", False)})  # 即使库中留有 enabled=False 也不拦截
    handle_command("/skill boot", console, None, state, _skill_runtime(store))
    out = _skill_out(console)
    assert "activated" in out
    assert state["skill_override"] == ["boot"]


def test_skill_activate_enabled_sets_override() -> None:
    console = _skill_console()
    state = {"skill_override": []}
    store = _fake_store({"boot": ("id-1", True)})
    handle_command("/skill boot", console, None, state, _skill_runtime(store))
    out = _skill_out(console)
    assert "activated" in out
    assert state["skill_override"] == ["boot"]


def test_skill_bare_subcommand_noargs_returns_usage() -> None:
    console = _skill_console()
    state = {"skill_override": []}
    handle_command("/skill search", console, None, state, _skill_runtime(_fake_store({})))
    out = _skill_out(console)
    assert "Usage" in out
    assert "activated" not in out, "已移除子命令不应被当 skill 名激活"
    assert state["skill_override"] == []


def test_skill_list_query_filters_skills() -> None:
    console = _skill_console()
    state = {"skill_override": []}

    class _Mgr(_NS):
        def list_skills(self):
            return [
                {"name": "frontend-design", "description": "ui design", "enabled": True,
                 "effective_rate": 0.9, "total_selections": 3, "allowed_tools": ()},
                {"name": "arxiv-paper", "description": "research papers", "enabled": True,
                 "effective_rate": 0.8, "total_selections": 2, "allowed_tools": ()},
            ]

    handle_command("/skill list frontend", console, None, state, _skill_runtime(mgr=_Mgr()))
    out = _skill_out(console)
    assert "frontend-design" in out
    assert "ui design" in out
    assert "arxiv-paper" not in out
    assert "[active]" not in out
    assert "(enabled)" not in out


def test_skill_list_flat_without_enabled_disabled_groups() -> None:
    class _Rec(_NS):
        pass

    class _Store(_NS):
        def list_active(self):
            return [
                _Rec(skill_id="1", name="on-skill", enabled=True,
                     description="d1", effective_rate=0.9, total_selections=3,
                     allowed_tools=("bash",)),
                _Rec(skill_id="2", name="off-skill", enabled=False,
                     description="d2", effective_rate=0.1, total_selections=0,
                     allowed_tools=()),
            ]

    class _Mgr(_NS):
        store = _Store()

        def list_skills(self):
            return [
                {"name": "on-skill", "description": "d1", "enabled": True,
                 "effective_rate": 0.9, "total_selections": 3, "allowed_tools": ("bash",)},
                {"name": "off-skill", "description": "d2", "enabled": False,
                 "effective_rate": 0.1, "total_selections": 0, "allowed_tools": ()},
            ]

    console = _skill_console()
    state = {"skill_override": ["on-skill"]}
    handle_command("/skill list", console, None, state, _skill_runtime(mgr=_Mgr()))
    out = _skill_out(console)
    assert "已启用" not in out and "已停用" not in out
    assert "on-skill" in out and "off-skill" in out
    assert "d1" in out and "d2" in out
    assert "eff=" not in out and "sel=" not in out and "tools=" not in out
    assert "● override" in out  # on-skill 在 override 集合


def test_skill_removed_install_prints_usage() -> None:
    console = _skill_console()
    state = {"skill_override": []}
    handle_command(
        "/skill install github:foo/bar", console, None, state,
        _skill_runtime(_fake_store({})),
    )
    out = _skill_out(console)
    assert "Usage" in out
    assert state["skill_override"] == []
