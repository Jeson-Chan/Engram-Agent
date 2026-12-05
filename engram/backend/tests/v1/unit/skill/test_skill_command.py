"""/skill 极简 4 组命令单测 — list [query] | <name>/off | evolve [<name>|new] | info [name]。"""
from __future__ import annotations

from io import StringIO

from rich.console import Console

from engram.backend.app.cli.commands import CommandContext, _cmd_skill, handle_command


def _ctx(state: dict, arg: str, runtime=None) -> tuple[CommandContext, StringIO]:
    buf = StringIO()
    ctx = CommandContext(
        console=Console(file=buf, force_terminal=False),
        renderer=None,
        state=state,
        runtime=runtime,
        arg=arg,
    )
    return ctx, buf


def test_skill_activate_sets_override():
    state: dict = {}
    ctx, buf = _ctx(state, "source-verification")
    _cmd_skill(ctx)
    assert state["skill_override"] == ["source-verification"]
    assert "activated" in buf.getvalue()


def test_skill_off_clears_override():
    state = {"skill_override": ["source-verification"]}
    ctx, _ = _ctx(state, "off")
    _cmd_skill(ctx)
    assert state["skill_override"] == []


def test_skill_no_arg_shows_usage_no_crash():
    state = {"skill_override": ["x"]}
    ctx, buf = _ctx(state, "")
    _cmd_skill(ctx)
    assert "Usage" in buf.getvalue()
    assert "(none)" not in buf.getvalue()


def test_skill_list_no_manager_no_crash():
    rt = type("R", (), {"skill_manager": None})()
    ctx, buf = _ctx({}, "list", runtime=rt)
    _cmd_skill(ctx)
    assert "not enabled" in buf.getvalue()


def test_skill_list_and_query_with_manager():
    mgr = type("M", (), {
        "list_skills": lambda self: [
            {
                "name": "source-verification",
                "description": "verify web sources",
                "effective_rate": 0.5,
                "total_selections": 4,
                "allowed_tools": ["web_search", "browse_page"],
                "enabled": True,
            },
            {
                "name": "legacy-disabled",
                "description": "old",
                "effective_rate": 0.1,
                "total_selections": 2,
                "allowed_tools": [],
                "enabled": False,
            },
        ],
        "search_builtin_skills": lambda self, q: [
            {
                "name": "deep-research",
                "description": "verify and synthesize",
                "category": "research",
                "is_active": False,
            }
        ] if "verify" in q else [],
    })()
    rt = type("R", (), {"skill_manager": mgr})()

    ctx1, buf1 = _ctx({"skill_override": ["source-verification"]}, "list", runtime=rt)
    _cmd_skill(ctx1)
    out1 = buf1.getvalue()
    assert "source-verification" in out1 and "● override" in out1
    assert "legacy-disabled" in out1

    ctx2, buf2 = _ctx({}, "list verify", runtime=rt)
    _cmd_skill(ctx2)
    out2 = buf2.getvalue()
    assert "source-verification" in out2
    assert "deep-research" in out2


def test_handle_command_dispatches_skill_activate_and_off():
    state: dict = {}
    console = Console(file=StringIO(), force_terminal=False)
    handle_command("/skill my-skill", console, None, state, None)
    assert state["skill_override"] == ["my-skill"]
    handle_command("/skill off", console, None, state, None)
    assert state["skill_override"] == []


def test_skill_override_persists_across_activations():
    state: dict = {}
    ctx1, _ = _ctx(state, "a")
    _cmd_skill(ctx1)
    assert state["skill_override"] == ["a"]
    ctx2, _ = _ctx(state, "b")
    _cmd_skill(ctx2)
    assert state["skill_override"] == ["b"]


def test_removed_subcommands_print_usage_never_activate():
    for removed in (
        "enable foo",
        "disable foo",
        "install ./foo",
        "search foo",
        "health foo",
        "history foo",
        "eval-history foo",
        "capture pattern foo",
    ):
        state: dict = {}
        ctx, buf = _ctx(state, removed)
        _cmd_skill(ctx)
        assert "Usage" in buf.getvalue()
        assert state.get("skill_override") is None
