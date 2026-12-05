"""SkillMetricsMiddleware — applied 打点 + completions/fallbacks 归因。

INVARIANT:
- awrap_tool_call: tool ∈ active skill.allowed_tools → _applied_ctx[sid]=True + journal skill.apply
- after_agent: 判 task_completed（run 级，与 skill 正交）+ 对 active skill 归因 record_outcome
  - tool-skill（有 allowed_tools）未命中工具 → applied=False
  - guidance-skill（无 allowed_tools）→ applied=None（不强判）
  - applied=None → 只 selections 已打，不归因 completion/fallback（INV#9）
- provenance 经 _ctx ContextVar 桥接（awrap_tool_call 无 state）
- 无 _applied_ctx（无 injection middleware）→ 降级，after_agent 跳过归因（§6.6）
- 无 store/journal 静默不报错（INV#13）
- aafter_agent 委托同步
"""
from __future__ import annotations

from typing import Any

from langchain.agents.middleware.types import AgentMiddleware
from langgraph.runtime import Runtime

from engram.backend.agents.middlewares.run_journal_middleware import _get_runtime_value
from engram.backend.agents.skill._ctx import _active_skills_ctx, _applied_ctx


class SkillMetricsMiddleware(AgentMiddleware):
    """applied + completions/fallbacks 打点，并在回合末非阻塞投递 L3 Eval / L2 Evolution。"""

    def __init__(self, store: Any, skill_manager: Any = None) -> None:
        self._store = store
        self._skill_manager = skill_manager

    async def awrap_tool_call(self, request: Any, handler: Any) -> Any:
        tool_call = getattr(request, "tool_call", None) or {}
        tool_name = tool_call.get("name", "") if isinstance(tool_call, dict) else ""
        runtime = getattr(request, "runtime", None)

        active_list = _active_skills_ctx.get()
        applied_map = _applied_ctx.get()
        if active_list and applied_map is not None and tool_name:
            journal = _get_runtime_value(runtime, "journal", None)
            for sid, allowed_tools in active_list:
                if tool_name in allowed_tools:
                    applied_map[sid] = True
                    if journal is not None:
                        try:
                            journal.append("skill.apply", {
                                "skill_id": sid, "tool_name": tool_name,
                            })
                        except Exception:
                            pass
            _applied_ctx.set(applied_map)

        return await handler(request)

    def after_agent(self, state: Any, runtime: Runtime) -> dict[str, Any] | None:
        store = _get_runtime_value(runtime, "skill_store") or self._store
        if store is None:
            return None
        run_id = _get_runtime_value(runtime, "run_id", None)

        metadata = state.get("metadata") or {}
        active_ids = metadata.get("active_skills") or []
        applied_map = _applied_ctx.get()
        task_completed = self._judge_task_completed(state)

        injected_skills: list[dict[str, Any]] = []
        l1_counted_ids: set[str] = set()

        for sid in active_ids:
            try:
                rec = store.get(sid)
            except Exception:
                rec = None
            applied = applied_map.get(sid) if applied_map else None
            # tool-skill 有 allowed_tools 但未命中 → False（有机会用没用）
            if rec and rec.allowed_tools and applied is None:
                applied = False
            # guidance-skill（无 allowed_tools）→ applied 保持 None
            try:
                store.record_outcome(sid, run_id, applied, task_completed)
            except Exception:
                pass
            if applied is not None:
                l1_counted_ids.add(sid)
            injected_skills.append({
                "skill_id": sid,
                "name": getattr(rec, "name", sid) if rec else sid,
                "description": getattr(rec, "description", "") if rec else "",
            })

        self._enqueue_post_run(
            state=state,
            runtime=runtime,
            run_id=str(run_id or ""),
            injected_skills=injected_skills,
            l1_counted_ids=l1_counted_ids,
            task_completed=task_completed,
        )
        return None

    def _enqueue_post_run(
        self,
        *,
        state: Any,
        runtime: Runtime,
        run_id: str,
        injected_skills: list[dict[str, Any]],
        l1_counted_ids: set[str],
        task_completed: bool,
    ) -> None:
        """将回合末 L3 Eval 与 L2 Evolution 任务非阻塞投递至后台 worker。"""
        mgr = self._skill_manager or _get_runtime_value(runtime, "skill_manager", None)
        if mgr is None or not hasattr(mgr, "get_post_run_worker"):
            return
        worker = mgr.get_post_run_worker()
        if worker is None:
            return
        eval_layer = mgr.get_eval_layer() if hasattr(mgr, "get_eval_layer") else None
        evo_mgr = mgr.get_evolution_manager() if hasattr(mgr, "get_evolution_manager") else None
        cfg = getattr(mgr, "config", None)
        evolve_enabled = (
            bool(getattr(cfg, "evolve_enabled", False)) if cfg is not None else (evo_mgr is not None)
        )
        effective_evo = evo_mgr if evolve_enabled else None
        if eval_layer is None and effective_evo is None:
            return

        eval_cfg = getattr(cfg, "eval_config", None)
        skip_no_skill = getattr(eval_cfg, "skip_no_skill", True)
        has_task_judge = getattr(eval_layer, "task_judge", None) is not None
        if not injected_skills and skip_no_skill and not has_task_judge and effective_evo is None:
            return

        from engram.backend.agents.skill.worker import SkillPostRunTask

        messages_summary, final_output = _summarize_messages(state)
        journal_events = _read_journal_events(runtime)
        worker.enqueue(SkillPostRunTask(
            run_id=run_id,
            injected_skills=tuple(injected_skills),
            messages_summary=messages_summary,
            final_output=final_output,
            journal_events=journal_events,
            task_completed=task_completed,
            l1_counted_ids=frozenset(l1_counted_ids),
        ))

    async def aafter_agent(self, state: Any, runtime: Runtime) -> dict[str, Any] | None:
        return self.after_agent(state, runtime)

    @staticmethod
    def _judge_task_completed(state: Any) -> bool:
        """run 级任务完成判定。近似代理信号，非 ground-truth（INV#8）。

        run 模式：final_report 生成 + 无硬失败。
        chat 模式（无 report）：无硬失败（宽松）。
        """
        errors = state.get("errors") or []
        hard_failures = [e for e in errors if not _is_success_error(e)]
        if state.get("final_report"):
            return len(hard_failures) == 0
        return len(hard_failures) == 0


def _is_success_error(e: Any) -> bool:
    """errors 条目是否为 success 类（非硬失败）。兼容 dict / AgentError dataclass。"""
    if isinstance(e, dict):
        return e.get("kind") == "success"
    return getattr(e, "kind", None) == "success"


def _summarize_messages(state: Any) -> tuple[str, str]:
    """提取截断的消息摘要与最终输出文本（供 L3 Eval）。"""
    messages = state.get("messages") or []
    parts: list[str] = []
    last_ai = ""
    for m in messages[-20:]:
        role = m.__class__.__name__.replace("Message", "").lower()
        content = getattr(m, "content", "")
        if isinstance(content, list):
            content = "".join(
                item.get("text", "") if isinstance(item, dict) else str(item)
                for item in content
            )
        text = str(content or "")
        if text:
            parts.append(f"[{role}] {text[:1000]}")
            if "ai" in role:
                last_ai = text
    summary = "\n".join(parts)[:8000]
    final_output = str(state.get("final_report") or last_ai or "")[:4000]
    return summary, final_output


def _read_journal_events(runtime: Runtime) -> tuple[dict[str, Any], ...]:
    """从当前 RunJournal 尽力读取近期事件（失败静默返空）。"""
    journal = _get_runtime_value(runtime, "journal", None)
    if journal is None:
        return ()
    events_path = getattr(journal, "events_path", None)
    if events_path is None:
        return ()
    try:
        import json
        from pathlib import Path

        p = Path(events_path)
        if not p.is_file():
            return ()
        events: list[dict[str, Any]] = []
        for block in p.read_text(encoding="utf-8").split("\n\n")[-50:]:
            block = block.strip()
            if not block:
                continue
            try:
                raw = json.loads(block)
                if isinstance(raw, dict):
                    events.append(raw)
            except Exception:
                continue
        return tuple(events)
    except Exception:
        return ()
