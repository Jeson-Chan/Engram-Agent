"""SkillPostRunWorker 单测 — 异步 L3 Eval 落库 + 防重复计数 + 周期进化 + flush/shutdown。"""
from __future__ import annotations

import json

from engram.backend.agents.skill import SkillManager
from engram.backend.agents.skill.config import SkillConfig, SkillEvalConfig
from engram.backend.agents.skill.eval import EvalLayer
from engram.backend.agents.skill.eval.analyzers.skill_judgment_analyzer import (
    SkillJudgmentAnalyzer,
)
from engram.backend.agents.skill.eval.analyzers.task_quality_judge import TaskQualityJudge
from engram.backend.agents.skill.store import InMemorySkillStore
from engram.backend.agents.skill.types import SkillLineage, SkillRecord
from engram.backend.agents.skill.worker import SkillPostRunTask, SkillPostRunWorker


class _MockEvalLLM:
    def invoke(self, messages):
        prompt = messages[0].content if messages else ""
        if "执行 trace" in prompt or "task_completion" in prompt:
            return type("R", (), {"content": json.dumps({
                "task_completion": 0.9,
                "response_quality": 0.85,
                "efficiency": 0.8,
                "tool_usage": 0.9,
                "rationale": "ok",
            })})()
        return type("R", (), {"content": json.dumps({
            "judgments": [
                {"skill_id": "tool_s__imp", "skill_applied": True, "deviation_note": "used tool"},
                {"skill_id": "guide_s__imp", "skill_applied": True, "deviation_note": "followed guide"},
            ],
            "suggestions": [],
        })})()


class _FakeEvoMgr:
    def __init__(self):
        self.cycle_calls = 0

    def run_cycle(self):
        self.cycle_calls += 1
        return []


def test_post_run_worker_runs_eval_avoids_double_count_and_triggers_cycle(tmp_path):
    (tmp_path / "skills").mkdir()
    cfg = SkillConfig(
        enabled=True,
        cooldown_path=str(tmp_path / "skills.cooldown.json"),
        skill_dirs=(str(tmp_path / "skills"),),
        include_builtin=False,
        evolve_enabled=True,
        eval_config=SkillEvalConfig(enabled=True),
    )
    mgr = SkillManager(cfg, store=InMemorySkillStore())
    mgr.store.register(SkillRecord(
        skill_id="tool_s__imp", name="tool_s", path="/p1", content_hash="h1",
        lineage=SkillLineage(origin="IMPORTED"), allowed_tools=("web_search",),
    ))
    mgr.store.register(SkillRecord(
        skill_id="guide_s__imp", name="guide_s", path="/p2", content_hash="h2",
        lineage=SkillLineage(origin="IMPORTED"), allowed_tools=(),
    ))
    # 模拟 L1 已打点：tool_s 已记 applied=True, completed=True；guide_s 只记 selection
    mgr.store.record_selection("tool_s__imp")
    mgr.store.record_outcome("tool_s__imp", "run-1", applied=True, task_completed=True)
    mgr.store.record_selection("guide_s__imp")
    mgr.store.record_outcome("guide_s__imp", "run-1", applied=None, task_completed=True)

    llm = _MockEvalLLM()
    evo = _FakeEvoMgr()
    mgr.set_evolution_manager(evo)
    mgr.set_eval_layer(EvalLayer(
        bridge=None,
        judgment_analyzer=SkillJudgmentAnalyzer(llm, mgr.store),
        task_judge=TaskQualityJudge(llm, mgr.store),
        runtime_tracker=None,
    ))

    worker = SkillPostRunWorker(mgr)
    worker.enqueue(SkillPostRunTask(
        run_id="run-1",
        injected_skills=(
            {"skill_id": "tool_s__imp", "name": "tool_s", "description": "d1"},
            {"skill_id": "guide_s__imp", "name": "guide_s", "description": "d2"},
        ),
        messages_summary="summary",
        final_output="final answer",
        task_completed=True,
        l1_counted_ids=frozenset({"tool_s__imp"}),
    ))
    assert worker.flush(timeout=5.0) is True
    worker.shutdown()

    # tool_s 不重复计数（仍是 1）；guide_s 由 L3 补全为 1
    assert mgr.store.get_metrics("tool_s__imp").applied == 1
    assert mgr.store.get_metrics("guide_s__imp").applied == 1
    # L3 SkillJudgment & TaskQualityScore 均已落库
    assert len(mgr.store.get_judgments("tool_s__imp")) == 1
    assert len(mgr.store.get_judgments("guide_s__imp")) == 1
    assert mgr.store.get_task_scores("run-1") is not None
    # run_cycle 被触发
    assert evo.cycle_calls == 1


def test_post_run_worker_and_metrics_skip_background_evolve_when_evolve_disabled(tmp_path):
    """evolve_enabled=False 时，即使手动缓存了 EvolutionManager，回合末后台也不得自动 run_cycle。"""
    from engram.backend.agents.middlewares.skill_metrics_middleware import (
        SkillMetricsMiddleware,
    )

    (tmp_path / "skills").mkdir()
    cfg = SkillConfig(
        enabled=True,
        cooldown_path=str(tmp_path / "skills.cooldown.json"),
        skill_dirs=(str(tmp_path / "skills"),),
        include_builtin=False,
        evolve_enabled=False,
        eval_config=SkillEvalConfig(enabled=True),
    )
    mgr = SkillManager(cfg, store=InMemorySkillStore())
    evo = _FakeEvoMgr()
    mgr.set_evolution_manager(evo)
    llm = _MockEvalLLM()
    mgr.set_eval_layer(EvalLayer(
        bridge=None,
        judgment_analyzer=SkillJudgmentAnalyzer(llm, mgr.store),
        task_judge=TaskQualityJudge(llm, mgr.store),
        runtime_tracker=None,
    ))

    worker = SkillPostRunWorker(mgr)
    worker.enqueue(SkillPostRunTask(
        run_id="run-no-bg-evo",
        injected_skills=(),
        messages_summary="summary",
        final_output="final answer",
        task_completed=True,
    ))
    assert worker.flush(timeout=5.0) is True
    worker.shutdown()
    assert evo.cycle_calls == 0

    # 当 eval_layer 也关闭且 evolve_enabled=False 时，即使有缓存的 evo_mgr，middleware 也不投递任务
    mgr.set_eval_layer(None)
    fake_worker = type("W", (), {"enqueued": [], "enqueue": lambda self, t: self.enqueued.append(t)})()
    mgr.set_post_run_worker(fake_worker)
    mw = SkillMetricsMiddleware(mgr.store, skill_manager=mgr)
    mw._enqueue_post_run(
        state={"messages": []},
        runtime=type("RT", (), {"context": {}})(),
        run_id="run-skip",
        injected_skills=[],
        l1_counted_ids=set(),
        task_completed=True,
    )
    assert fake_worker.enqueued == []
