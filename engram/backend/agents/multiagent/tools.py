"""tools.py — 动态生成 specialist tool + subagent tool。

设计（spec.md tools.py Requirement + design.md §3）:
- make_specialist_tool(name, specialist, context_summarizer, result_summarizer) → BaseTool
- make_subagent_tool(subagent_provider, context_summarizer, result_summarizer) → BaseTool
- tool schema 精简：LLM 只填 3 参数（goal + success_criteria + sandbox_id 可选）
- tool handler 内部编排：ContextSummarizer → specialist.invoke → ResultSummarizer → 返 JSON
- specialist 失败返 error JSON（LLM 决策 retry/fallback，INV#6 pairing 完整性）
- 新增 specialist 只注册到 SpecialistRegistry，factory 自动生成 tool，零代码侵入
- ThreadState via ContextVar（OrchestrationMiddleware Batch 9 设置）
"""
from __future__ import annotations

import asyncio
import contextvars
import inspect
import json
import time
from typing import Any, cast

from langchain_core.tools import BaseTool, StructuredTool

from engram.backend.agents.multiagent.context_summarizer import ContextSummarizer
from engram.backend.agents.multiagent.exceptions import (
    SpecialistError,
    SubagentError,
    SubagentSpawnDepthError,
)
from engram.backend.agents.multiagent.redaction import redact_secrets
from engram.backend.agents.multiagent.result_summarizer import ResultSummarizer
from engram.backend.agents.multiagent.runtimes.subagent_runtime import (
    MAX_SPAWN_DEPTH,
    get_spawn_depth,
    get_subagent_deadline,
    get_subagent_pi_calls,
)
from engram.backend.agents.multiagent.specialist import SpecialistAgent
from engram.backend.agents.multiagent.subagent import SubagentProvider
from engram.backend.agents.multiagent.types import (
    SpecialistRequest,
    SubagentRequest,
)
from engram.backend.agents.sandbox.integration.context import get_sandbox_id
from engram.backend.agents.state.types import ThreadState

MAX_PI_CALLS_PER_SUBAGENT = 2
PI_DEADLINE_MARGIN_SECONDS = 15

_current_state: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "multiagent_state", default=None,
)


def set_current_state(state: dict | ThreadState) -> None:
    """OrchestrationMiddleware 调用：设置当前 ThreadState 供 tool handler 读取。"""
    _current_state.set(cast(dict, state))


def get_current_state() -> ThreadState:
    """tool handler 调用：获取当前 ThreadState（未设置时返空 dict）。"""
    return cast(ThreadState, _current_state.get() or {})


def _extract_sandbox_id(state: dict | ThreadState, sandbox_id: str | None) -> str | None:
    if sandbox_id is not None:
        return sandbox_id
    sandbox = state.get("sandbox")
    if isinstance(sandbox, dict) and sandbox.get("sandbox_id"):
        return sandbox.get("sandbox_id")
    return get_sandbox_id()


def _write_decision_log_async(
    writer: Any, specialist_name: str, goal: str, success_criteria: str, result: Any,
) -> None:
    """异步写 DecisionLogRecord（L3 扩展，fire-and-forget）.

    lazy import L3 类型避免循环依赖（同 L1 metrics.py pattern）.
    failure_category 从 result 获取（L2 ResultSummarizer 输出，可能为 None）.
    """
    import uuid
    from engram.backend.agents.journal.events import utc_now_iso
    from engram.backend.agents.multiagent.eval.types import DecisionLogRecord
    from engram.backend.agents.multiagent.evolution.types import FailureCategory

    failure_category = getattr(result, "failure_category", None)
    if isinstance(failure_category, str):
        try:
            failure_category = FailureCategory(failure_category)
        except ValueError:
            failure_category = None

    record = DecisionLogRecord(
        log_id=str(uuid.uuid4()),
        specialist_name=specialist_name,
        task_id=str(uuid.uuid4()),
        goal=redact_secrets(goal),
        success_criteria=redact_secrets(success_criteria),
        failure_category=failure_category,
        success_criteria_met=1 if getattr(result, "success", False) else 0,
        lesson_text=None,  # MVP 不生成 lesson，L3 后置分析留 follow-up
        timestamp=utc_now_iso(),
    )
    writer.write_async(record)


def _check_spawn_depth_error(
    *,
    suggestion: str,
    allow_from_subagent: bool = False,
) -> str | None:
    depth = get_spawn_depth()
    if depth > MAX_SPAWN_DEPTH or (depth >= MAX_SPAWN_DEPTH and not allow_from_subagent):
        depth_err = SubagentSpawnDepthError(
            depth=depth + 1,
            max_depth=MAX_SPAWN_DEPTH,
        )
        return json.dumps({
            "success": False,
            "error": {
                "type": type(depth_err).__name__,
                "message": str(depth_err),
            },
            "suggestion": suggestion,
        })
    return None


def _check_budget_error(name: str, budget_guard: Any | None) -> str | None:
    if budget_guard is None:
        return None
    from types import SimpleNamespace

    cost = SimpleNamespace(tokens=0, cost_usd=0.0, calls=1)
    budget_result = budget_guard.check_and_record(name, cost)
    if not budget_result.allowed:
        return json.dumps({
            "success": False,
            "error": {
                "type": "BudgetExceeded",
                "message": redact_secrets(f"{name} budget exceeded: {budget_result.reason}"),
                "remaining": {
                    "tokens": budget_result.remaining.tokens if budget_result.remaining else 0,
                    "cost_usd": budget_result.remaining.cost_usd if budget_result.remaining else 0.0,
                    "calls": budget_result.remaining.calls if budget_result.remaining else 0,
                },
                "fallback_target": "lead",
            },
            "suggestion": f"{name} daily budget exceeded, lead agent should execute task directly or wait UTC 0 reset.",
        })
    return None


def _format_delegate_error(exc: Exception, *, suggestion: str) -> str:
    return json.dumps({
        "success": False,
        "error": {
            "type": type(exc).__name__,
            "message": redact_secrets(str(exc)),
        },
        "suggestion": suggestion,
    })


def _format_evaluated_result(evaluated: Any, *, specialist_override: str | None = None) -> str:
    return json.dumps({
        "success": evaluated.success,
        "summary": redact_secrets(str(evaluated.summary)),
        "specialist": specialist_override if specialist_override is not None else evaluated.specialist_name,
        "gap_analysis": redact_secrets(str(evaluated.gap_analysis)),
        "artifacts": [
            {
                "path": redact_secrets(str(a.path)),
                "type": redact_secrets(str(a.artifact_type)),
            }
            for a in evaluated.artifacts
        ],
    })


def _has_native_async(obj: Any, attr: str) -> bool:
    fn = getattr(obj, attr, None)
    if not callable(fn):
        return False
    if inspect.iscoroutinefunction(fn):
        return True
    return type(fn).__name__ not in ("MagicMock", "NonCallableMagicMock")


def make_specialist_tool(
    name: str,
    specialist: SpecialistAgent,
    context_summarizer: ContextSummarizer,
    result_summarizer: ResultSummarizer,
    *,
    max_steps: int = 50,
    timeout_seconds: int = 600,
    version_dag: Any | None = None,
    budget_guard: Any | None = None,
    decision_log_writer: Any | None = None,
    allow_from_subagent: bool = False,
) -> BaseTool:
    """Factory：为 specialist 动态生成 delegate_to_<name> tool。

    tool handler 内部编排：ContextSummarizer → specialist.invoke/ainvoke → ResultSummarizer → JSON。
    LLM 只填 3 参数（goal + success_criteria + sandbox_id 可选），其余内部处理。
    L2 扩展：version_dag 非 None 时读 is_active SkillInjectionTemplate；
    budget_guard 非 None 时 check_and_record，超限返 BudgetExceeded JSON。
    L3 扩展：decision_log_writer 非 None 时异步写 DecisionLogRecord（fire-and-forget）。
    """

    def _prepare(
        goal: str,
        success_criteria: str,
        sandbox_id: str | None,
    ) -> tuple[SpecialistRequest | None, str | None]:
        depth = get_spawn_depth()
        depth_err = _check_spawn_depth_error(
            suggestion="leaf subagent cannot delegate recursively; complete the task directly",
            allow_from_subagent=allow_from_subagent,
        )
        if depth_err is not None:
            return None, depth_err

        effective_timeout = timeout_seconds
        pi_calls: list[int] | None = None
        if depth >= 1 and name == "pi":
            pi_calls = get_subagent_pi_calls()
            if pi_calls is not None and pi_calls[0] >= MAX_PI_CALLS_PER_SUBAGENT:
                return None, json.dumps({
                    "success": False,
                    "error": {
                        "type": "PiCallBudgetExceeded",
                        "message": (
                            f"subagent may call delegate_to_pi at most "
                            f"{MAX_PI_CALLS_PER_SUBAGENT} times"
                        ),
                    },
                    "suggestion": "summarize current results and report gaps",
                })
            deadline = get_subagent_deadline()
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining < PI_DEADLINE_MARGIN_SECONDS:
                    return None, json.dumps({
                        "success": False,
                        "error": {
                            "type": "SubagentDeadlineTooClose",
                            "message": (
                                f"only {max(0, int(remaining))}s remaining "
                                "in parent subagent budget"
                            ),
                        },
                        "suggestion": "complete and summarize without further delegation",
                    })
                effective_timeout = min(
                    timeout_seconds,
                    max(10, int(remaining - PI_DEADLINE_MARGIN_SECONDS)),
                )

        budget_err = _check_budget_error(name, budget_guard)
        if budget_err is not None:
            return None, budget_err

        if pi_calls is not None:
            pi_calls[0] += 1

        state = get_current_state()
        resolved_sandbox_id = _extract_sandbox_id(state, sandbox_id)
        context_summary = context_summarizer.summarize(state, goal, success_criteria)

        request = SpecialistRequest(
            goal=goal,
            success_criteria=success_criteria,
            context_summary=context_summary,
            sandbox_id=resolved_sandbox_id,
            artifacts_path=state.get("metadata", {}).get("artifacts_path"),
            max_steps=max_steps,
            timeout_seconds=effective_timeout,
        )
        return request, None

    def _finalize(raw: Any, goal: str, success_criteria: str) -> str:
        result = result_summarizer.summarize(
            raw.raw_output,
            list(raw.artifacts),
            goal,
            success_criteria,
        )
        if decision_log_writer is not None:
            _write_decision_log_async(decision_log_writer, name, goal, success_criteria, result)
        return _format_evaluated_result(result)

    def _sync_delegate(
        goal: str,
        success_criteria: str,
        sandbox_id: str | None = None,
    ) -> str:
        request, err_json = _prepare(goal, success_criteria, sandbox_id)
        if err_json is not None or request is None:
            return err_json or ""
        try:
            raw = specialist.invoke(request)
        except (SpecialistError, SubagentError) as e:
            return _format_delegate_error(e, suggestion="retry, fallback to another specialist, or self-do")
        return _finalize(raw, goal, success_criteria)

    async def _async_delegate(
        goal: str,
        success_criteria: str,
        sandbox_id: str | None = None,
    ) -> str:
        request, err_json = _prepare(goal, success_criteria, sandbox_id)
        if err_json is not None or request is None:
            return err_json or ""
        try:
            if _has_native_async(specialist, "ainvoke"):
                raw = await specialist.ainvoke(request)  # type: ignore[attr-defined]
            else:
                ctx = contextvars.copy_context()
                raw = await asyncio.to_thread(ctx.run, specialist.invoke, request)
        except (SpecialistError, SubagentError) as e:
            return _format_delegate_error(e, suggestion="retry, fallback to another specialist, or self-do")
        return _finalize(raw, goal, success_criteria)

    return StructuredTool.from_function(
        func=_sync_delegate,
        coroutine=_async_delegate,
        name=f"delegate_to_{name}",
        description=(
            "Delegate task to specialist. Provide goal and success_criteria. "
            "sandbox_id optional (uses thread sandbox if omitted)."
        ),
    )


def make_subagent_tool(
    subagent_provider: SubagentProvider,
    context_summarizer: ContextSummarizer,
    result_summarizer: ResultSummarizer,
    *,
    max_steps: int = 20,
    timeout_seconds: int = 300,
) -> BaseTool:
    """Factory：生成 delegate_to_subagent tool（Engram self-copy subagent）。

    leaf role（INV#4）：子 agent tool_groups 不含 multiagent，不能 spawn。
    shared thread sandbox（INV#3）：复用父 sandbox_id。
    """

    def _prepare(
        goal: str,
        success_criteria: str,
        sandbox_id: str | None,
    ) -> tuple[SubagentRequest | None, str | None]:
        depth_err = _check_spawn_depth_error(
            suggestion="leaf subagent cannot spawn nested subagents; complete the task directly",
        )
        if depth_err is not None:
            return None, depth_err

        state = get_current_state()
        resolved_sandbox_id = _extract_sandbox_id(state, sandbox_id)
        context_summary = context_summarizer.summarize(state, goal, success_criteria)

        request = SubagentRequest(
            goal=goal,
            success_criteria=success_criteria,
            context_summary=context_summary,
            sandbox_id=resolved_sandbox_id,
            artifacts_path=state.get("metadata", {}).get("artifacts_path"),
            max_steps=max_steps,
            timeout_seconds=timeout_seconds,
        )
        return request, None

    def _finalize(sub_result: Any, goal: str, success_criteria: str) -> str:
        evaluated = result_summarizer.summarize(
            sub_result.summary,
            list(sub_result.artifacts),
            goal,
            success_criteria,
        )
        return _format_evaluated_result(evaluated, specialist_override="subagent")

    def _sync_delegate(
        goal: str,
        success_criteria: str,
        sandbox_id: str | None = None,
    ) -> str:
        request, err_json = _prepare(goal, success_criteria, sandbox_id)
        if err_json is not None or request is None:
            return err_json or ""
        try:
            sub_result = subagent_provider.spawn(request)
        except (SubagentError, SpecialistError) as e:
            return _format_delegate_error(e, suggestion="retry, fallback to specialist, or self-do")
        return _finalize(sub_result, goal, success_criteria)

    async def _async_delegate(
        goal: str,
        success_criteria: str,
        sandbox_id: str | None = None,
    ) -> str:
        request, err_json = _prepare(goal, success_criteria, sandbox_id)
        if err_json is not None or request is None:
            return err_json or ""
        try:
            if _has_native_async(subagent_provider, "aspawn"):
                sub_result = await subagent_provider.aspawn(request)  # type: ignore[attr-defined]
            else:
                ctx = contextvars.copy_context()
                sub_result = await asyncio.to_thread(ctx.run, subagent_provider.spawn, request)
        except (SubagentError, SpecialistError) as e:
            return _format_delegate_error(e, suggestion="retry, fallback to specialist, or self-do")
        return _finalize(sub_result, goal, success_criteria)

    return StructuredTool.from_function(
        func=_sync_delegate,
        coroutine=_async_delegate,
        name="delegate_to_subagent",
        description=(
            "Delegate task to a Engram self-copy subagent (leaf role, isolated context, shared sandbox). "
            "Provide goal and success_criteria."
        ),
    )
