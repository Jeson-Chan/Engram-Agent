"""OrchestrationMiddleware — 横切打点 + 产物汇总。

设计（spec.md OrchestrationMiddleware Requirement + design.md §6）:
- awrap_tool_call 拦截 delegate_to_* → 打点四计数器 + 写 ThreadState.orchestration
- 不做编排决策（调谁是 LLM 决定，soft routing）
- specialist 失败转 error ToolMessage（pairing 完整性，INV#6）
- 挂载位置在 ToolCall 后
- set_current_state 供 tool handler 读取 ThreadState
"""
from __future__ import annotations

import json
import threading
from collections.abc import Awaitable, Callable
from typing import Any, override

from langchain.agents.middleware.types import (
    AgentMiddleware,
    ModelCallResult,
    ModelRequest,
    ModelResponse,
)
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Command

from engram.backend.agents.middlewares.run_journal_middleware import _get_runtime_value
from engram.backend.agents.multiagent.metrics import MultiAgentMetricsStore
from engram.backend.agents.multiagent.redaction import redact_secrets
from engram.backend.agents.multiagent.tools import set_current_state
from engram.backend.agents.multiagent.types import ArtifactRef
from engram.backend.agents.state.types import ThreadState

_MAX_TRACKED_RUNS = 128


def _tool_text(result: Any) -> str:
    if isinstance(result, ToolMessage):
        content = result.content
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(
                item.get("text", "") if isinstance(item, dict) else str(item)
                for item in content if item
            )
        return str(content)
    if isinstance(result, Command):
        update = result.update or {}
        messages = update.get("messages", [])
        if messages:
            return _tool_text(messages[0])
    return str(result)


class OrchestrationMiddleware(AgentMiddleware):
    """横切打点 + 产物汇总。

    拦截 delegate_to_* tool 调用：
    - Before handler: set_current_state + record_selection + record_invoked
    - After handler: record_completion/record_fallback + write orchestration state
    - specialist 失败转 error ToolMessage（pairing 完整性，INV#6）
    非 delegate_to_* 工具直接 passthrough。
    """

    state_schema = ThreadState

    def __init__(
        self,
        metrics_store: MultiAgentMetricsStore | None = None,
        l2_trigger_middleware: Any | None = None,
        budget_guard: Any | None = None,
    ) -> None:
        self._metrics = metrics_store
        self._l2_trigger_middleware = l2_trigger_middleware
        self._budget_guard = budget_guard
        self._delegations_lock = threading.Lock()
        self._run_delegations: dict[str, dict[str, int]] = {}

    @staticmethod
    def _resolve_run_key(runtime: Any) -> str:
        run_id = _get_runtime_value(runtime, "run_id")
        if isinstance(run_id, (str, int)) and str(run_id):
            return str(run_id)
        return "_default"

    def _record_delegation(self, runtime: Any, specialist_name: str) -> None:
        run_key = self._resolve_run_key(runtime)
        with self._delegations_lock:
            if run_key not in self._run_delegations:
                if len(self._run_delegations) >= _MAX_TRACKED_RUNS:
                    oldest = next(iter(self._run_delegations))
                    self._run_delegations.pop(oldest, None)
                self._run_delegations[run_key] = {}
            counts = self._run_delegations[run_key]
            counts[specialist_name] = counts.get(specialist_name, 0) + 1

    def _delegation_counts(self, runtime: Any) -> dict[str, int]:
        run_key = self._resolve_run_key(runtime)
        with self._delegations_lock:
            return dict(self._run_delegations.get(run_key, {}))

    def _build_dispatch_directive(self, runtime: Any) -> str | None:
        counts = self._delegation_counts(runtime)
        specialist_override = _get_runtime_value(runtime, "specialist_override")
        subagent_dispatch = _get_runtime_value(runtime, "subagent_dispatch")

        if specialist_override == "pi":
            if counts.get("pi", 0) == 0:
                return (
                    "<dispatch_directive>\n"
                    "The user explicitly requested the Pi coding specialist for this coding/sandbox task. "
                    "Invoke `delegate_to_pi` to complete the task before synthesizing your final answer.\n"
                    "</dispatch_directive>"
                )
            return None

        if isinstance(subagent_dispatch, dict):
            mode = subagent_dispatch.get("mode")
            count = subagent_dispatch.get("count")
            explicit = bool(subagent_dispatch.get("explicit", False))
            sub_count = counts.get("subagent", 0)

            if (
                mode == "count"
                and isinstance(count, int)
                and not isinstance(count, bool)
                and count >= 1
                and sub_count < count
            ):
                remaining = count - sub_count
                return (
                    "<dispatch_directive>\n"
                    f"The user requested parallel research using {count} subagents "
                    f"(completed so far: {sub_count}, remaining: {remaining}). "
                    f"Decompose the task into {remaining} distinct, complementary sub-tasks and "
                    f"emit ALL {remaining} `delegate_to_subagent` tool calls in PARALLEL in this single response "
                    "(do not dispatch them one turn at a time) before synthesizing your final answer.\n"
                    "</dispatch_directive>"
                )

            if mode == "auto" and explicit and sub_count == 0:
                return (
                    "<dispatch_directive>\n"
                    "The user explicitly invoked `/subagent` for parallel subagent research. "
                    "Decompose the task into appropriate complementary parallel sub-tasks "
                    "(typically 2-4) and emit ALL `delegate_to_subagent` tool calls in PARALLEL "
                    "in this single response before synthesizing your final answer.\n"
                    "</dispatch_directive>"
                )

        return None

    def _inject_dispatch_directive(
        self, request: ModelRequest, *, enforce_tool_choice: bool = False
    ) -> ModelRequest:
        runtime = getattr(request, "runtime", None)
        directive = self._build_dispatch_directive(runtime)
        if not directive:
            return request
        new_messages = [
            *request.messages,
            HumanMessage(
                content=directive,
                name="orchestration_dispatch_directive",
                additional_kwargs={"hide_from_ui": True},
            ),
        ]
        override_kwargs: dict[str, Any] = {"messages": new_messages}
        subagent_dispatch = _get_runtime_value(runtime, "subagent_dispatch")
        if enforce_tool_choice and isinstance(subagent_dispatch, dict):
            counts = self._delegation_counts(runtime)
            if counts.get("subagent", 0) == 0:
                req_tools = getattr(request, "tools", None) or []
                has_sub_tool = any(
                    (getattr(t, "name", None) or (t.get("name") if isinstance(t, dict) else None))
                    == "delegate_to_subagent"
                    for t in req_tools
                )
                if has_sub_tool and getattr(request, "tool_choice", None) is None:
                    mode = subagent_dispatch.get("mode")
                    count = subagent_dispatch.get("count")
                    if mode == "count" and count == 1:
                        override_kwargs["tool_choice"] = "delegate_to_subagent"
                    else:
                        # Named tool_choice disables parallel tool calling in OpenAI/DeepSeek APIs;
                        # use "required" so multiple delegate_to_subagent calls fire concurrently.
                        override_kwargs["tool_choice"] = "required"
        return request.override(**override_kwargs)

    @override
    def wrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelCallResult | AIMessage:
        patched = self._inject_dispatch_directive(request, enforce_tool_choice=True)
        try:
            return handler(patched)
        except Exception:
            if getattr(patched, "tool_choice", None) in ("delegate_to_subagent", "required"):
                return handler(self._inject_dispatch_directive(request, enforce_tool_choice=False))
            raise

    @override
    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelCallResult | AIMessage:
        patched = self._inject_dispatch_directive(request, enforce_tool_choice=True)
        try:
            return await handler(patched)
        except Exception:
            if getattr(patched, "tool_choice", None) in ("delegate_to_subagent", "required"):
                return await handler(
                    self._inject_dispatch_directive(request, enforce_tool_choice=False)
                )
            raise

    def _is_delegate_tool(self, tool_name: str) -> bool:
        return tool_name.startswith("delegate_to_")

    def _extract_specialist_name(self, tool_name: str) -> str:
        return tool_name.removeprefix("delegate_to_")

    def _is_success(self, result: Any) -> bool:
        text = _tool_text(result)
        try:
            data = json.loads(text)
            return bool(data.get("success", False))
        except (json.JSONDecodeError, TypeError):
            return False

    def _build_orchestration_update(
        self,
        specialist_name: str,
        result: Any,
    ) -> dict[str, Any]:
        artifacts: list[ArtifactRef] = []
        text = _tool_text(result)
        try:
            data = json.loads(text)
            for a in data.get("artifacts", []):
                artifacts.append(
                    ArtifactRef(
                        path=redact_secrets(str(a.get("path", ""))),
                        artifact_type=redact_secrets(str(a.get("type", ""))),
                        specialist_name=specialist_name,
                    )
                )
        except (json.JSONDecodeError, TypeError):
            pass
        return {
            "active_specialists": [specialist_name],
            "specialist_artifacts": artifacts,
        }

    def _before_handler(
        self,
        request: ToolCallRequest,
        specialist_name: str,
    ) -> None:
        state = request.state if isinstance(request.state, dict) else {}
        set_current_state(state)
        self._record_delegation(getattr(request, "runtime", None), specialist_name)
        if self._metrics:
            self._metrics.record_selection(specialist_name)
            self._metrics.record_invoked(specialist_name)

    def _after_handler(
        self,
        specialist_name: str,
        result: Any,
    ) -> dict[str, Any]:
        success = self._is_success(result)
        if self._metrics:
            if success:
                self._metrics.record_completion(specialist_name)
            else:
                self._metrics.record_fallback(specialist_name)
        return self._build_orchestration_update(specialist_name, result)

    def _make_error_response(
        self,
        request: ToolCallRequest,
        exc: Exception,
        specialist_name: str,
    ) -> Command:
        call_id = request.tool_call.get("id", "")
        error_msg = ToolMessage(
            content=json.dumps({
                "success": False,
                "error": {
                    "type": type(exc).__name__,
                    "message": redact_secrets(str(exc)),
                },
                "suggestion": "retry, fallback to another specialist, or self-do",
            }),
            tool_call_id=call_id,
            status="error",
        )
        orch = {"active_specialists": [specialist_name], "specialist_artifacts": []}
        return Command(update={"messages": [error_msg], "orchestration": orch})

    @override
    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Any],
    ) -> Any:
        tool_name = request.tool_call.get("name", "")
        if tool_name == "verify_subagent_outputs":
            set_current_state(request.state if isinstance(request.state, dict) else {})
            return handler(request)
        if not self._is_delegate_tool(tool_name):
            return handler(request)

        specialist_name = self._extract_specialist_name(tool_name)
        self._before_handler(request, specialist_name)

        try:
            result = handler(request)
        except Exception as exc:
            if self._metrics:
                self._metrics.record_fallback(specialist_name)
            return self._make_error_response(request, exc, specialist_name)

        orch_update = self._after_handler(specialist_name, result)

        if isinstance(result, Command):
            merged = dict(result.update or {})
            merged["orchestration"] = orch_update
            return Command(update=merged)

        return Command(update={"messages": [result], "orchestration": orch_update})

    @override
    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[Any]],
    ) -> Any:
        tool_name = request.tool_call.get("name", "")
        if tool_name == "verify_subagent_outputs":
            set_current_state(request.state if isinstance(request.state, dict) else {})
            return await handler(request)
        if not self._is_delegate_tool(tool_name):
            return await handler(request)

        specialist_name = self._extract_specialist_name(tool_name)
        self._before_handler(request, specialist_name)

        try:
            result = await handler(request)
        except Exception as exc:
            if self._metrics:
                self._metrics.record_fallback(specialist_name)
            return self._make_error_response(request, exc, specialist_name)

        orch_update = self._after_handler(specialist_name, result)

        if isinstance(result, Command):
            merged = dict(result.update or {})
            merged["orchestration"] = orch_update
            return Command(update=merged)

        return Command(update={"messages": [result], "orchestration": orch_update})
