"""SkillPostRunWorker — 生产回合末异步评估与自进化串行后台队列。

单线程守护队列：
1. 执行 L3 EvalLayer（SkillJudgmentAnalyzer + TaskQualityJudge + EvalRun 审计）
2. 执行 EvolutionManager.run_cycle()（含 GitRatchet 退化回滚 + MetricMonitorTrigger）
"""
from __future__ import annotations

import asyncio
import json
import logging
import queue
import threading
import uuid
from dataclasses import dataclass
from typing import Any

from engram.backend.agents.journal.events import utc_now_iso

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SkillPostRunTask:
    """单次 agent 回合结束后的不可变评估/进化任务快照。"""

    run_id: str
    injected_skills: tuple[dict[str, Any], ...] = ()
    messages_summary: str = ""
    final_output: str = ""
    journal_events: tuple[dict[str, Any], ...] = ()
    task_completed: bool = True
    l1_counted_ids: frozenset[str] = frozenset()


class SkillPostRunWorker:
    """单线程后台守护队列，串行消化 L3 Eval 与 L2 Evolution 任务。"""

    def __init__(self, skill_manager: Any) -> None:
        self._skill_manager = skill_manager
        self._queue: queue.Queue[SkillPostRunTask | None] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._cond = threading.Condition()
        self._pending = 0
        self._stopped = False

    def _ensure_thread_locked(self) -> None:
        """在持有 _cond 锁的前提下确保后台线程运行。"""
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._run_loop,
            name="skill-post-run-worker",
            daemon=True,
        )
        self._thread.start()

    def start(self) -> None:
        """启动单线程后台 worker（幂等）。"""
        with self._cond:
            self._stopped = False
            self._ensure_thread_locked()

    def enqueue(self, task: SkillPostRunTask) -> None:
        """非阻塞投递任务；若未启动则自动启动后台线程（与 shutdown 原子互斥）。"""
        with self._cond:
            if self._stopped:
                return
            self._pending += 1
            self._ensure_thread_locked()
            self._queue.put(task)

    def flush(self, timeout: float = 5.0) -> bool:
        """等待当前所有已入队任务完成，超时返回 False。"""
        with self._cond:
            return self._cond.wait_for(lambda: self._pending == 0, timeout=timeout)

    def shutdown(self, timeout: float = 2.0) -> None:
        """通知后台线程在排空已入队任务后退出并等待收尾。"""
        with self._cond:
            if self._stopped:
                return
            self._stopped = True
            thread = self._thread
            if thread is not None and thread.is_alive():
                self._queue.put(None)
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)

    def _run_loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                self._queue.task_done()
                break
            try:
                self._process_task(item)
            except Exception as exc:
                logger.warning("SkillPostRunWorker task failed: %s", exc)
            finally:
                self._queue.task_done()
                with self._cond:
                    self._pending = max(0, self._pending - 1)
                    if self._pending == 0:
                        self._cond.notify_all()

    def _process_task(self, task: SkillPostRunTask) -> None:
        mgr = self._skill_manager
        store = getattr(mgr, "store", None)
        eval_layer = None
        if hasattr(mgr, "get_eval_layer"):
            try:
                eval_layer = mgr.get_eval_layer()
            except Exception as exc:
                logger.warning("get_eval_layer failed: %s", exc)
        evo_mgr = None
        if hasattr(mgr, "get_evolution_manager"):
            try:
                evo_mgr = mgr.get_evolution_manager()
            except Exception as exc:
                logger.warning("get_evolution_manager failed: %s", exc)
        cfg = getattr(mgr, "config", None)
        eval_cfg = getattr(cfg, "eval_config", None)

        # 1. L3 EvalLayer
        if eval_layer is not None:
            skip_no_skill = getattr(eval_cfg, "skip_no_skill", True)
            analyzer = getattr(eval_layer, "judgment_analyzer", None)
            if analyzer is not None and (task.injected_skills or not skip_no_skill):
                try:
                    judgments, suggestions = asyncio.run(analyzer.analyze_execution(
                        task_id=task.run_id,
                        journal_events=list(task.journal_events),
                        messages_summary=task.messages_summary,
                        injected_skills=list(task.injected_skills),
                        task_completed=task.task_completed,
                        skip_counter_skill_ids=task.l1_counted_ids,
                    ))
                    self._save_eval_run(
                        store,
                        layer="execution",
                        skill_ids=tuple(s["skill_id"] for s in task.injected_skills),
                        payload={
                            "judgments": len(judgments),
                            "suggestions": len(suggestions),
                        },
                    )
                except Exception as exc:
                    logger.warning("SkillJudgmentAnalyzer failed: %s", exc)

            task_judge = getattr(eval_layer, "task_judge", None)
            if task_judge is not None:
                try:
                    score = asyncio.run(task_judge.judge_task(
                        task_id=task.run_id,
                        execution_trace=task.messages_summary,
                        final_output=task.final_output,
                    ))
                    if score is not None:
                        self._save_eval_run(
                            store,
                            layer="task",
                            skill_ids=tuple(s["skill_id"] for s in task.injected_skills),
                            payload={"overall_score": score.overall_score},
                        )
                except Exception as exc:
                    logger.warning("TaskQualityJudge failed: %s", exc)

        # 2. L2 Evolution + GitRatchet（严格受 evolve_enabled 门控，防止手动 /skill evolve 懒装配后误开启后台巡检）
        evolve_enabled = bool(getattr(cfg, "evolve_enabled", False)) if cfg is not None else True
        if evo_mgr is not None and evolve_enabled:
            try:
                evo_mgr.run_cycle()
            except Exception as exc:
                logger.warning("EvolutionManager.run_cycle failed: %s", exc)

    @staticmethod
    def _save_eval_run(
        store: Any,
        layer: str,
        skill_ids: tuple[str, ...],
        payload: dict[str, Any],
    ) -> None:
        if store is None or not hasattr(store, "save_eval_run"):
            return
        try:
            from engram.backend.agents.skill.eval.types import EvalRun

            store.save_eval_run(EvalRun(
                eval_run_id=f"er_{uuid.uuid4().hex[:12]}",
                eval_layer=layer,  # type: ignore[arg-type]
                skill_ids=skill_ids,
                result_json=json.dumps(payload, ensure_ascii=False),
                timestamp=utc_now_iso(),
            ))
        except Exception:
            pass
