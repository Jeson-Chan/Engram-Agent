"""/skill info [name] 命令单测（Phase 4 Gateway-First）— 经由 Gateway /skills/info 聚合健康/演化/评估。"""
from __future__ import annotations

from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from rich.console import Console

from engram.backend.agents.skill import SkillManager
from engram.backend.agents.skill.config import SkillConfig
from engram.backend.agents.skill.eval.types import SkillJudgment
from engram.backend.agents.skill.evolution.types import EvolutionRecord
from engram.backend.agents.skill.store import InMemorySkillStore
from engram.backend.app.client.gateway_client import GatewayClient
from engram.backend.app.gateway.main import create_app


@pytest.fixture()
def mgr(tmp_path: Path) -> SkillManager:
    cfg = SkillConfig(
        enabled=True,
        cooldown_path=str(tmp_path / "skills.cooldown.json"),
        skill_dirs=(str(tmp_path / "skills"),),
        include_builtin=False,
    )
    (tmp_path / "skills").mkdir(exist_ok=True)
    m = SkillManager(cfg, store=InMemorySkillStore())
    skill_md = tmp_path / "skills" / "test-skill" / "SKILL.md"
    skill_md.parent.mkdir(parents=True, exist_ok=True)
    skill_md.write_text("---\nname: test-skill\ndescription: test\n---\n# Test\nbody", encoding="utf-8")
    m.load_startup()
    return m


class _Ctx:
    def __init__(self, arg: str, gateway):
        self.arg = arg
        self.gateway = gateway
        self._buf = StringIO()
        self.console = Console(file=self._buf, force_terminal=False, width=120)
        self.state: dict = {}

    def output(self) -> str:
        return self._buf.getvalue()


def _gateway_for_mgr(mgr: SkillManager | None, in_memory_gateway_stores: dict):
    rt = SimpleNamespace(skill_manager=mgr)
    app = create_app(
        runtime_factory=lambda: rt,
        bind_host="127.0.0.1",
        auth_token="tok",
        **in_memory_gateway_stores,
    )
    return app


def test_info_specific_skill_aggregates_health_evolution_and_judgments(
    mgr: SkillManager, in_memory_gateway_stores: dict
) -> None:
    from engram.backend.app.cli.commands import _cmd_skill

    rec = mgr.store.get_active("test-skill")
    assert rec is not None
    mgr.store.record_evolution(EvolutionRecord(
        evolution_id="e1",
        skill_name="test-skill",
        evolution_type="FIX",
        trigger="METRIC",
        baseline_id=rec.skill_id,
        candidate_id="test-skill__cand",
        failure_focus="fix",
        mutation_diff="+ line",
        eval_score=0.9,
        gate_decision="accept",
        created_version_id="test-skill__cand",
        timestamp="2026-07-21T09:00:00Z",
    ))
    mgr.store.save_judgment(SkillJudgment(
        judgment_id="j1",
        skill_id=rec.skill_id,
        skill_name="test-skill",
        task_id="t1",
        skill_applied=True,
        deviation_note="followed ok",
        timestamp="2026-07-21T10:00:00Z",
    ))

    app = _gateway_for_mgr(mgr, in_memory_gateway_stores)
    with TestClient(app) as tc:
        gw = GatewayClient("http://testserver", token="tok", client=tc)
        ctx = _Ctx("info test-skill", gw)
        _cmd_skill(ctx)
    output = ctx.output()
    assert "test-skill" in output
    assert "最近演进记录" in output
    assert "最近评估记录" in output
    assert "t1" in output


def test_info_all_skills(mgr: SkillManager, in_memory_gateway_stores: dict) -> None:
    from engram.backend.app.cli.commands import _cmd_skill

    app = _gateway_for_mgr(mgr, in_memory_gateway_stores)
    with TestClient(app) as tc:
        gw = GatewayClient("http://testserver", token="tok", client=tc)
        ctx = _Ctx("info", gw)
        _cmd_skill(ctx)
    output = ctx.output()
    assert "test-skill" in output
    assert "Skill 健康概览" in output


def test_info_skill_not_found(mgr: SkillManager, in_memory_gateway_stores: dict) -> None:
    from engram.backend.app.cli.commands import _cmd_skill

    app = _gateway_for_mgr(mgr, in_memory_gateway_stores)
    with TestClient(app) as tc:
        gw = GatewayClient("http://testserver", token="tok", client=tc)
        ctx = _Ctx("info nonexistent", gw)
        _cmd_skill(ctx)
    output = ctx.output()
    assert "not found" in output.lower()


def test_info_no_skill_manager(in_memory_gateway_stores: dict) -> None:
    from engram.backend.app.cli.commands import _cmd_skill

    app = _gateway_for_mgr(None, in_memory_gateway_stores)
    with TestClient(app) as tc:
        gw = GatewayClient("http://testserver", token="tok", client=tc)
        ctx = _Ctx("info", gw)
        _cmd_skill(ctx)
    output = ctx.output()
    assert "not enabled" in output.lower()
