"""/skill info [name] 命令单测 — 合并原 health + history + eval-history。"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from engram.backend.agents.skill import SkillManager
from engram.backend.agents.skill.config import SkillConfig
from engram.backend.agents.skill.eval.types import SkillJudgment
from engram.backend.agents.skill.evolution.types import EvolutionRecord


@pytest.fixture()
def mgr(tmp_path: Path) -> SkillManager:
    cfg = SkillConfig(
        enabled=True,
        db_path=str(tmp_path / "test_cmd.db"),
        skill_dirs=(str(tmp_path / "skills"),),
        include_builtin=False,
    )
    (tmp_path / "skills").mkdir(exist_ok=True)
    m = SkillManager(cfg)
    skill_md = tmp_path / "skills" / "test-skill" / "SKILL.md"
    skill_md.parent.mkdir(parents=True, exist_ok=True)
    skill_md.write_text("---\nname: test-skill\ndescription: test\n---\n# Test\nbody", encoding="utf-8")
    m.load_startup()
    return m


class _Ctx:
    def __init__(self, arg: str, runtime):
        self.arg = arg
        self.runtime = runtime
        self.console = MagicMock()
        self.state = {}


def _runtime_with_mgr(mgr):
    rt = MagicMock()
    rt.skill_manager = mgr
    return rt


def test_info_specific_skill_aggregates_health_evolution_and_judgments(mgr: SkillManager):
    from engram.backend.app.cli.commands import _cmd_skill

    rec = mgr.store.get_active("test-skill")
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

    ctx = _Ctx("info test-skill", _runtime_with_mgr(mgr))
    _cmd_skill(ctx)
    output = " ".join(str(c) for c in ctx.console.print.call_args_list)
    assert "test-skill" in output
    assert "Recent evolutions" in output
    assert "Recent evals" in output
    assert "t1" in output


def test_info_all_skills(mgr: SkillManager):
    from engram.backend.app.cli.commands import _cmd_skill

    ctx = _Ctx("info", _runtime_with_mgr(mgr))
    _cmd_skill(ctx)
    output = " ".join(str(c) for c in ctx.console.print.call_args_list)
    assert "test-skill" in output


def test_info_skill_not_found(mgr: SkillManager):
    from engram.backend.app.cli.commands import _cmd_skill

    ctx = _Ctx("info nonexistent", _runtime_with_mgr(mgr))
    _cmd_skill(ctx)
    output = " ".join(str(c) for c in ctx.console.print.call_args_list)
    assert "not found" in output.lower()


def test_info_no_skill_manager():
    from engram.backend.app.cli.commands import _cmd_skill

    rt = MagicMock()
    rt.skill_manager = None
    ctx = _Ctx("info", rt)
    _cmd_skill(ctx)
    output = " ".join(str(c) for c in ctx.console.print.call_args_list)
    assert "not enabled" in output.lower()
