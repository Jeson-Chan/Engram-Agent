"""EvolutionManager — 自进化闭环编排。

run_cycle：扫所有 trigger → focus → mutate → eval → gate → create_version/record + journal。
evolve_skill：手动 FIX（/skill evolve）。
capture_skill：手动 CAPTURED（/skill capture）。

2a 同步触发。asyncio 后台留 2b（todo_docs/03 §3.8）。
"""
from __future__ import annotations

import logging
import uuid
from typing import Any

from engram.backend.agents.journal.events import utc_now_iso
from engram.backend.agents.skill.evolution.types import (
    EvalContext,
    EvolutionContext,
    EvolutionRecord,
)
from engram.backend.agents.skill.types import SkillRecord

logger = logging.getLogger(__name__)


class EvolutionManager:
    """编排：trigger → focus → mutate → eval → gate → create_version/record + journal。

    2a 同步。支持 FIX + CAPTURED（DERIVED 留 2b）。
    """

    def __init__(
        self,
        store: Any,
        triggers: list[Any],
        focuser: Any,
        mutator: Any,
        eval_bridge: Any,
        gate: Any,
        llm: Any | None = None,
        journal: Any | None = None,
        ratchet: Any | None = None,
    ) -> None:
        self._store = store
        self._triggers = triggers
        self._focuser = focuser
        self._mutator = mutator
        self._eval_bridge = eval_bridge
        self._gate = gate
        self._llm = llm
        self._journal = journal
        self._ratchet = ratchet

    def run_cycle(self) -> list[EvolutionRecord]:
        """先检查 GitRatchet 退化回滚，再扫所有 trigger 跑一轮自进化（单点异常隔离）。"""
        if self._ratchet is not None:
            self._check_ratchets()
        records: list[EvolutionRecord] = []
        for trigger in self._triggers:
            try:
                contexts = trigger.should_trigger(self._store)
            except Exception as exc:
                logger.warning("Evolution trigger %s failed: %s", type(trigger).__name__, exc)
                continue
            for ctx in contexts:
                try:
                    rec = self._run_evolution(ctx)
                except Exception as exc:
                    target_name = ctx.target_skill.name if ctx.target_skill is not None else ctx.suggested_name
                    logger.warning("Evolution failed for skill %s: %s", target_name, exc)
                    continue
                if rec is not None:
                    records.append(rec)
                # anti-loop：MetricMonitorTrigger 标记已进化
                if ctx.target_skill is not None and hasattr(trigger, "mark_evolved"):
                    self._mark_trigger_evolved(trigger, ctx.target_skill)
        return records

    def _mark_trigger_evolved(self, trigger: Any, skill: SkillRecord) -> None:
        """安全通知 trigger 记录冷却锚点（确保持久化路径已初始化）。"""
        try:
            if hasattr(trigger, "_ensure_cooldown_loaded"):
                trigger._ensure_cooldown_loaded(self._store)
            try:
                trigger.mark_evolved(
                    skill.name,
                    skill.total_selections,
                    skill_id=skill.skill_id,
                )
            except TypeError:
                trigger.mark_evolved(
                    skill.name,
                    skill.total_selections,
                )
        except Exception as exc:
            logger.warning("mark_evolved failed for %s: %s", skill.name, exc)

    def _check_ratchets(self) -> list[str]:
        """检查所有已演化 active skill 是否退化，退化则自动回滚并记 journal。"""
        rolled_back: list[str] = []
        if self._ratchet is None:
            return rolled_back
        try:
            active = self._store.list_active()
        except Exception:
            return rolled_back
        for rec in active:
            if rec.lineage.generation <= 0:
                continue
            try:
                target_id = self._ratchet.check_and_rollback(self._store, rec)
            except Exception as exc:
                logger.warning("GitRatchet check_and_rollback failed for %s: %s", rec.skill_id, exc)
                target_id = None
            if target_id is not None:
                rolled_back.append(target_id)
                if self._journal is not None:
                    try:
                        self._journal.append("skill.rollback", {
                            "skill_name": rec.name,
                            "from_skill_id": rec.skill_id,
                            "to_skill_id": target_id,
                        })
                    except Exception:
                        pass
        return rolled_back

    def evolve_skill(self, skill_name: str) -> EvolutionRecord:
        """手动触发单 skill FIX 进化（/skill evolve <name>）。"""
        from engram.backend.agents.skill.evolution.triggers.metric_monitor import (
            build_failure_evidence,
        )

        rec = self._store.get_active(skill_name)
        if rec is None:
            raise ValueError(f"skill not found: {skill_name}")
        direction = "手动触发进化"
        evidence = build_failure_evidence(self._store, rec, direction)
        ctx = EvolutionContext(
            trigger="METRIC",
            evolution_type="FIX",
            target_skill=rec,
            failure_evidence=evidence,
            fix_direction=direction,
        )
        result = self._run_evolution(ctx)
        if result is None:
            raise RuntimeError("evolution produced no record")
        for trigger in self._triggers:
            if hasattr(trigger, "mark_evolved"):
                self._mark_trigger_evolved(trigger, rec)
        return result

    def capture_skill(self, pattern: str, suggested_name: str) -> EvolutionRecord:
        """手动 CAPTURED 沉淀新 skill（/skill capture）。"""
        # 优先用 CaptureTrigger.manual_capture（若注册）
        from engram.backend.agents.skill.evolution.triggers.capture_trigger import CaptureTrigger
        ctx: EvolutionContext | None = None
        for t in self._triggers:
            if isinstance(t, CaptureTrigger):
                ctx = t.manual_capture(pattern, suggested_name)
                break
        if ctx is None:
            ctx = EvolutionContext(
                trigger="CAPTURE",
                evolution_type="CAPTURED",
                target_skill=None,
                capture_pattern=pattern,
                suggested_name=suggested_name,
            )
        result = self._run_evolution(ctx)
        if result is None:
            raise RuntimeError("capture produced no record")
        return result

    def _run_evolution(self, ctx: EvolutionContext) -> EvolutionRecord | None:
        """跑单次进化闭环。返 EvolutionRecord（accept/reject 均记）。"""
        # 1. focus
        ctx = self._focuser.focus(ctx, self._store)
        # 2. mutate
        candidate, diff = self._mutator.mutate(ctx, self._llm)
        # 3. eval & 4. gate（若评估/门控异常，清理临时 staging 防孤儿文件残留）
        baseline = ctx.target_skill
        metrics_baseline = None
        if baseline is not None:
            try:
                metrics_baseline = self._store.get_metrics(baseline.skill_id)
            except Exception:
                metrics_baseline = None
        try:
            eval_ctx = EvalContext(
                baseline=baseline if baseline is not None else candidate,
                candidate=candidate,
                metrics_baseline=metrics_baseline,
            )
            eval_result = self._eval_bridge.evaluate(eval_ctx)
            # 4. gate（传递 has_diff 防止空改动上线）
            has_diff = bool(diff.strip())
            try:
                decision = self._gate.decide(candidate, baseline, eval_result, has_diff=has_diff)
            except TypeError:
                decision = self._gate.decide(candidate, baseline, eval_result)
        except Exception:
            if hasattr(self._mutator, "cleanup_staging"):
                try:
                    self._mutator.cleanup_staging(candidate)
                except Exception as cleanup_exc:
                    logger.debug("cleanup_staging failed for %s: %s", candidate.skill_id, cleanup_exc)
            raise
        # 5. promote + create_version if accept; else cleanup staging
        created_id: str | None = None
        effective_decision = decision.recommendation
        if decision.recommendation in ("accept", "accept_new_best"):
            promoted_ok = True
            pre_promote_path = candidate.path
            if hasattr(self._mutator, "promote_candidate"):
                try:
                    candidate = self._mutator.promote_candidate(candidate)
                except Exception as exc:
                    promoted_ok = False
                    effective_decision = "reject"
                    logger.warning("promote_candidate failed for %s: %s", candidate.skill_id, exc)
                    if hasattr(self._mutator, "cleanup_staging"):
                        try:
                            self._mutator.cleanup_staging(candidate)
                        except Exception:
                            pass
            if promoted_ok:
                parent_id = baseline.skill_id if baseline is not None else ""
                try:
                    created_id = self._store.create_version(parent_id, candidate, candidate.lineage.origin)
                except Exception as exc:
                    logger.warning("create_version failed for %s: %s", candidate.skill_id, exc)
                    created_id = None
                    effective_decision = "reject"
                    # 回滚已写入磁盘的孤儿版本，避免磁盘与数据库状态漂移
                    if hasattr(self._mutator, "rollback_promoted"):
                        try:
                            self._mutator.rollback_promoted(candidate)
                        except Exception as rb_exc:
                            logger.debug("rollback_promoted failed for %s: %s", candidate.skill_id, rb_exc)
                    elif candidate.path != pre_promote_path:
                        try:
                            from pathlib import Path

                            orphan = Path(candidate.path)
                            if orphan.is_file():
                                orphan.unlink(missing_ok=True)
                        except OSError:
                            pass
        else:
            if hasattr(self._mutator, "cleanup_staging"):
                try:
                    self._mutator.cleanup_staging(candidate)
                except Exception:
                    pass
        # 6. record
        rec = EvolutionRecord(
            evolution_id=f"evo_{uuid.uuid4().hex[:12]}",
            skill_name=candidate.name,
            evolution_type=ctx.evolution_type,
            trigger=ctx.trigger,
            baseline_id=baseline.skill_id if baseline is not None else None,
            candidate_id=candidate.skill_id,
            failure_focus=ctx.fix_direction or ctx.capture_pattern,
            mutation_diff=diff,
            eval_score=eval_result.score,
            gate_decision=effective_decision,
            created_version_id=created_id,
            timestamp=utc_now_iso(),
        )
        try:
            self._store.record_evolution(rec)
        except Exception as exc:
            logger.warning("record_evolution failed for %s: %s", candidate.skill_id, exc)
        # 7. journal
        if self._journal is not None:
            self._emit_journal(ctx, decision, rec)
        return rec

    def _emit_journal(
        self, ctx: EvolutionContext, decision: Any, rec: EvolutionRecord,
    ) -> None:
        """journal 事件：skill.evolve / skill.captured / skill.evolve_rejected。

        仅当门控接受且持久化建版真正成功（created_version_id 非空）时发出成功事件。
        """
        accepted_and_persisted = (
            rec.gate_decision in ("accept", "accept_new_best")
            and rec.created_version_id is not None
        )
        if not accepted_and_persisted:
            event_type = "skill.evolve_rejected"
        elif ctx.evolution_type == "CAPTURED":
            event_type = "skill.captured"
        else:
            event_type = "skill.evolve"
        if self._journal is None:
            return
        try:
            self._journal.append(event_type, {
                "evolution_id": rec.evolution_id,
                "skill_name": rec.skill_name,
                "evolution_type": rec.evolution_type,
                "eval_score": rec.eval_score,
                "gate_decision": rec.gate_decision,
                "created_version_id": rec.created_version_id,
            })
        except Exception:
            pass
