"""/skill evolve 与 /skill info 命令单测（Phase 4 Gateway-First）。"""
from __future__ import annotations

from io import StringIO
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from rich.console import Console

from engram.backend.agents.skill import SkillConfig, SkillManager
from engram.backend.agents.skill.store import InMemorySkillStore
from engram.backend.app.cli.commands import CommandContext, _cmd_skill, handle_command
from engram.backend.app.client.gateway_client import GatewayClient
from engram.backend.app.gateway.main import create_app


class _FakeEvoGateway:
    def __init__(self, *, raises: Exception | None = None, accepted: bool = True) -> None:
        self.raises = raises
        self.accepted = accepted
        self.cycle_called = 0
        self.captured_calls: list[tuple[str, str]] = []
        self.evolved_calls: list[str] = []

    def evolve_skills(
        self,
        *,
        mode: str = "cycle",
        skill_name: str | None = None,
        pattern: str | None = None,
    ) -> dict[str, Any]:
        if self.raises is not None:
            raise self.raises
        if mode == "cycle":
            self.cycle_called += 1
            return {
                "mode": "cycle",
                "processed": 1,
                "records": [
                    {
                        "skill_name": "sv",
                        "evolution_type": "refine",
                        "eval_score": 0.9,
                        "gate_decision": "accept" if self.accepted else "reject",
                        "accepted": self.accepted,
                    }
                ],
            }
        if mode == "capture":
            self.captured_calls.append((pattern or "", skill_name or ""))
            return {
                "mode": "capture",
                "skill_name": skill_name or "captured",
                "evolution_type": "capture",
                "eval_score": 0.85,
                "gate_decision": "accept" if self.accepted else "reject",
                "accepted": self.accepted,
            }
        self.evolved_calls.append(skill_name or "")
        return {
            "mode": "skill",
            "skill_name": skill_name or "",
            "evolution_type": "refine",
            "eval_score": 0.92,
            "gate_decision": "accept" if self.accepted else "reject",
            "accepted": self.accepted,
        }


def _ctx(state: dict[str, Any], arg: str, gateway: Any = None) -> tuple[CommandContext, StringIO]:
    buf = StringIO()
    return (
        CommandContext(
            console=Console(file=buf, force_terminal=False),
            renderer=None,
            state=state,
            gateway=gateway,
            arg=arg,
        ),
        buf,
    )


def test_skill_evolve_success() -> None:
    gw = _FakeEvoGateway()
    ctx, buf = _ctx({}, "evolve sv", gateway=gw)
    _cmd_skill(ctx)
    assert gw.evolved_calls == ["sv"]
    assert "Evolved 'sv'" in buf.getvalue()


def test_skill_evolve_rejected_does_not_claim_success() -> None:
    gw = _FakeEvoGateway(accepted=False)
    ctx, buf = _ctx({}, "evolve sv", gateway=gw)
    _cmd_skill(ctx)
    assert "Evolution rejected for 'sv'" in buf.getvalue()


def test_skill_evolve_error_reported() -> None:
    gw = _FakeEvoGateway(raises=RuntimeError("Skill evolution not enabled"))
    ctx, buf = _ctx({}, "evolve sv", gateway=gw)
    _cmd_skill(ctx)
    assert "not enabled" in buf.getvalue()


def test_skill_evolve_no_arg_runs_cycle() -> None:
    gw = _FakeEvoGateway()
    ctx, buf = _ctx({}, "evolve", gateway=gw)
    _cmd_skill(ctx)
    assert gw.cycle_called == 1
    assert "Evolution cycle finished" in buf.getvalue()


def test_skill_evolve_new_with_name_and_pattern() -> None:
    gw = _FakeEvoGateway()
    ctx, buf = _ctx({}, "evolve new new-skill 信源核验流程", gateway=gw)
    _cmd_skill(ctx)
    assert gw.captured_calls == [("信源核验流程", "new-skill")]
    assert "Captured 'new-skill'" in buf.getvalue()


def test_skill_evolve_new_pattern_only() -> None:
    gw = _FakeEvoGateway()
    ctx, _ = _ctx({}, "evolve new 总结提PR前跑测试的流程", gateway=gw)
    _cmd_skill(ctx)
    assert gw.captured_calls == [("总结提PR前跑测试的流程", "")]


def test_skill_evolve_new_empty_usage() -> None:
    gw = _FakeEvoGateway()
    ctx, buf = _ctx({}, "evolve new", gateway=gw)
    _cmd_skill(ctx)
    assert "Usage:" in buf.getvalue()


def test_handle_command_dispatches_evolve() -> None:
    gw = _FakeEvoGateway()
    console = Console(file=StringIO(), force_terminal=False)
    handle_command("/skill evolve sv", console, None, {}, gw)
    assert gw.evolved_calls == ["sv"]


def test_handle_command_dispatches_evolve_new() -> None:
    gw = _FakeEvoGateway()
    console = Console(file=StringIO(), force_terminal=False)
    handle_command("/skill evolve new new-skill pattern", console, None, {}, gw)
    assert gw.captured_calls == [("pattern", "new-skill")]


def test_manual_skill_evolve_lazy_builds_through_gateway(
    tmp_path: Path, in_memory_gateway_stores: dict[str, Any]
) -> None:
    """ENGRAM_SKILL_ENABLED=true 且 evolve_enabled=False 时，经由 Gateway /skills/evolve 按需构建可用。"""
    (tmp_path / "skills").mkdir()
    cfg = SkillConfig(
        enabled=True,
        cooldown_path=str(tmp_path / "skills.cooldown.json"),
        skill_dirs=(str(tmp_path / "skills"),),
        include_builtin=False,
        evolve_enabled=False,
    )
    mgr = SkillManager(cfg, store=InMemorySkillStore())
    assert mgr.get_evolution_manager() is None

    fake_reg = type("Reg", (), {"get_model": lambda self, name: FakeListChatModel(responses=["ok"])})()
    rt = type("R", (), {"skill_manager": mgr, "capability_registry": fake_reg, "thread_journal": None})()
    app = create_app(
        runtime_factory=lambda: rt,
        bind_host="127.0.0.1",
        auth_token="tok",
        **in_memory_gateway_stores,
    )

    with TestClient(app) as tc:
        gw = GatewayClient("http://testserver", token="tok", client=tc)
        buf = StringIO()
        handle_command("/skill evolve", Console(file=buf, force_terminal=False), None, {}, gw)

    out = buf.getvalue()
    assert "not enabled" not in out.lower()
    assert "Evolution cycle finished" in out
    assert mgr.get_evolution_manager() is not None


def test_manual_skill_evolve_reports_missing_model_and_disabled_module(
    tmp_path: Path, in_memory_gateway_stores: dict[str, Any]
) -> None:
    (tmp_path / "skills").mkdir()
    mgr = SkillManager(
        SkillConfig(
            enabled=True,
            cooldown_path=str(tmp_path / "skills.cooldown.json"),
            skill_dirs=(str(tmp_path / "skills"),),
            include_builtin=False,
            evolve_enabled=False,
        ),
        store=InMemorySkillStore(),
    )
    rt_no_model = type("R", (), {"skill_manager": mgr, "capability_registry": None, "thread_journal": None})()
    app1 = create_app(
        runtime_factory=lambda: rt_no_model,
        bind_host="127.0.0.1",
        auth_token="tok",
        **in_memory_gateway_stores,
    )
    with TestClient(app1) as tc1:
        gw1 = GatewayClient("http://testserver", token="tok", client=tc1)
        buf1 = StringIO()
        handle_command("/skill evolve", Console(file=buf1, force_terminal=False), None, {}, gw1)
        assert "researcher model not configured" in buf1.getvalue()

    rt_no_mgr = type("R", (), {"skill_manager": None})()
    app2 = create_app(
        runtime_factory=lambda: rt_no_mgr,
        bind_host="127.0.0.1",
        auth_token="tok",
        **in_memory_gateway_stores,
    )
    with TestClient(app2) as tc2:
        gw2 = GatewayClient("http://testserver", token="tok", client=tc2)
        buf2 = StringIO()
        handle_command("/skill evolve", Console(file=buf2, force_terminal=False, width=200), None, {}, gw2)
        assert "Skill module not enabled" in " ".join(buf2.getvalue().split())
