"""/skill 极简 4 组命令单测（Phase 4 Gateway-First）— list [query] | <name>/off | evolve | info。"""
from __future__ import annotations

from io import StringIO
from typing import Any

from rich.console import Console

from engram.backend.app.cli.commands import CommandContext, _cmd_skill, handle_command


class _FakeSkillGateway:
    def __init__(
        self,
        skills: list[dict[str, Any]] | None = None,
        *,
        builtin: list[dict[str, Any]] | None = None,
        enabled: bool = True,
    ) -> None:
        self._skills = skills or []
        self._builtin = builtin or []
        self._enabled = enabled

    def list_skills(self, q: str | None = None) -> dict[str, Any]:
        if not self._enabled:
            return {"enabled": False, "skills": []}
        if not q:
            return {"enabled": True, "skills": list(self._skills)}
        ql = q.lower()
        seen: set[str] = set()
        matches: list[dict[str, Any]] = []
        for s in self._skills:
            if ql in s["name"].lower() or ql in (s.get("description") or "").lower():
                seen.add(s["name"])
                matches.append(s)
        for b in self._builtin:
            if b["name"] not in seen and (
                ql in b["name"].lower() or ql in (b.get("description") or "").lower()
            ):
                seen.add(b["name"])
                matches.append(b)
        return {"enabled": True, "skills": matches}


def _ctx(state: dict[str, Any], arg: str, gateway: Any = None) -> tuple[CommandContext, StringIO]:
    buf = StringIO()
    ctx = CommandContext(
        console=Console(file=buf, force_terminal=False),
        renderer=None,
        state=state,
        gateway=gateway,
        arg=arg,
    )
    return ctx, buf


def test_skill_activate_sets_override() -> None:
    state: dict[str, Any] = {}
    gw = _FakeSkillGateway([{"name": "source-verification", "description": "verify"}])
    ctx, buf = _ctx(state, "source-verification", gateway=gw)
    _cmd_skill(ctx)
    assert state["skill_override"] == ["source-verification"]
    assert "activated" in buf.getvalue()


def test_skill_off_clears_override() -> None:
    state = {"skill_override": ["source-verification"]}
    ctx, _ = _ctx(state, "off")
    _cmd_skill(ctx)
    assert state["skill_override"] == []


def test_skill_no_arg_shows_usage_no_crash() -> None:
    state = {"skill_override": ["x"]}
    ctx, buf = _ctx(state, "")
    _cmd_skill(ctx)
    assert "Usage" in buf.getvalue()
    assert "(none)" not in buf.getvalue()


def test_skill_list_no_manager_no_crash() -> None:
    ctx, buf = _ctx({}, "list", gateway=_FakeSkillGateway([], enabled=False))
    _cmd_skill(ctx)
    assert "not enabled" in buf.getvalue()


def test_skill_list_and_query_with_manager() -> None:
    gw = _FakeSkillGateway(
        skills=[
            {"name": "source-verification", "description": "verify web sources"},
            {"name": "legacy-disabled", "description": "old"},
        ],
        builtin=[
            {"name": "deep-research", "description": "verify and synthesize"},
        ],
    )

    ctx1, buf1 = _ctx({"skill_override": ["source-verification"]}, "list", gateway=gw)
    _cmd_skill(ctx1)
    out1 = buf1.getvalue()
    assert "source-verification" in out1 and "● override" in out1
    assert "legacy-disabled" in out1

    ctx2, buf2 = _ctx({}, "list verify", gateway=gw)
    _cmd_skill(ctx2)
    out2 = buf2.getvalue()
    assert "source-verification" in out2
    assert "deep-research" in out2


def test_handle_command_dispatches_skill_activate_and_off() -> None:
    state: dict[str, Any] = {}
    console = Console(file=StringIO(), force_terminal=False)
    gw = _FakeSkillGateway([{"name": "my-skill", "description": "d"}])
    handle_command("/skill my-skill", console, None, state, gw)
    assert state["skill_override"] == ["my-skill"]
    handle_command("/skill off", console, None, state, gw)
    assert state["skill_override"] == []


def test_skill_override_persists_across_activations() -> None:
    state: dict[str, Any] = {}
    gw = _FakeSkillGateway([{"name": "a", "description": ""}, {"name": "b", "description": ""}])
    ctx1, _ = _ctx(state, "a", gateway=gw)
    _cmd_skill(ctx1)
    assert state["skill_override"] == ["a"]
    ctx2, _ = _ctx(state, "b", gateway=gw)
    _cmd_skill(ctx2)
    assert state["skill_override"] == ["b"]


def test_removed_subcommands_print_usage_never_activate() -> None:
    gw = _FakeSkillGateway([])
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
        state: dict[str, Any] = {}
        ctx, buf = _ctx(state, removed, gateway=gw)
        _cmd_skill(ctx)
        assert "Usage" in buf.getvalue()
        assert state.get("skill_override") is None
