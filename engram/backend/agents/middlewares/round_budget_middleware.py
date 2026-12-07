"""RoundBudgetMiddleware — enforce per-run round budget and emit round_start custom events."""

from __future__ import annotations

import threading
from collections.abc import Awaitable, Callable
from typing import Any, override

from langchain.agents.middleware.types import AgentMiddleware
from langchain_core.messages import SystemMessage, ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.runtime import Runtime

from engram.backend.agents.middlewares.run_journal_middleware import _get_runtime_value
from engram.backend.agents.state.types import ThreadState

_MAX_TRACKED_RUNS = 256


class RoundBudgetMiddleware(AgentMiddleware):
    """Track model rounds per run_id, emit round_start events, and enforce max_loop_steps."""

    state_schema = ThreadState

    def __init__(self, default_max_rounds: int = 20) -> None:
        self._default_max_rounds = max(1, int(default_max_rounds))
        self._lock = threading.Lock()
        self._round_counts: dict[str, int] = {}
        self._max_rounds_by_run: dict[str, int] = {}

    @staticmethod
    def _cap_dict(store: dict[str, int], limit: int = _MAX_TRACKED_RUNS) -> None:
        while len(store) >= limit:
            oldest = next(iter(store))
            store.pop(oldest, None)

    def _resolve_run_and_max(self, runtime: Any) -> tuple[str, int]:
        raw_run_id = _get_runtime_value(runtime, "run_id", None)
        raw_thread_id = _get_runtime_value(runtime, "thread_id", None)
        run_id = str(raw_run_id or raw_thread_id or "default")

        raw_max = _get_runtime_value(runtime, "max_loop_steps", None)
        max_rounds = self._default_max_rounds
        if raw_max is not None and not isinstance(raw_max, bool):
            try:
                parsed = int(raw_max)
                if parsed >= 1:
                    max_rounds = parsed
            except (TypeError, ValueError):
                pass
        return run_id, max_rounds

    @staticmethod
    def _emit_round_start(current_round: int, max_rounds: int) -> None:
        try:
            from langgraph.config import get_stream_writer

            get_stream_writer()({
                "type": "round_start",
                "round": current_round,
                "max_rounds": max_rounds,
            })
        except Exception:
            pass

    @override
    def before_agent(self, state: Any, runtime: Runtime) -> dict[str, Any] | None:
        run_id, _ = self._resolve_run_and_max(runtime)
        with self._lock:
            self._round_counts.pop(run_id, None)
            self._max_rounds_by_run.pop(run_id, None)
        return None

    @override
    async def abefore_agent(self, state: Any, runtime: Runtime) -> dict[str, Any] | None:
        return self.before_agent(state, runtime)

    @override
    def before_model(self, state: Any, runtime: Runtime) -> dict[str, Any] | None:
        run_id, max_rounds = self._resolve_run_and_max(runtime)
        with self._lock:
            if run_id not in self._round_counts:
                self._cap_dict(self._round_counts)
            if run_id not in self._max_rounds_by_run:
                self._cap_dict(self._max_rounds_by_run)
            current_round = self._round_counts.get(run_id, 0) + 1
            self._round_counts[run_id] = current_round
            self._max_rounds_by_run[run_id] = max_rounds

        self._emit_round_start(current_round, max_rounds)
        if current_round == max_rounds:
            return {
                "messages": [
                    SystemMessage(
                        content=(
                            f"Round budget reached ({current_round}/{max_rounds}). "
                            "Do not call any more tools; synthesize and provide your final answer now."
                        )
                    )
                ]
            }
        return None

    @override
    async def abefore_model(self, state: Any, runtime: Runtime) -> dict[str, Any] | None:
        return self.before_model(state, runtime)

    def _check_exhausted(self, request: ToolCallRequest) -> ToolMessage | None:
        run_id, resolved_max = self._resolve_run_and_max(request.runtime)
        with self._lock:
            current_round = self._round_counts.get(run_id, 0)
            max_rounds = self._max_rounds_by_run.get(run_id, resolved_max)
        if current_round > max_rounds:
            return ToolMessage(
                content=(
                    f"Round budget exhausted ({max_rounds}/{max_rounds}). "
                    "Tools are disabled for this run; provide your final response immediately."
                ),
                tool_call_id=request.tool_call.get("id", ""),
                name=request.tool_call.get("name", ""),
                status="error",
            )
        return None

    @override
    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Any],
    ) -> Any:
        blocked = self._check_exhausted(request)
        if blocked is not None:
            return blocked
        return handler(request)

    @override
    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[Any]],
    ) -> Any:
        blocked = self._check_exhausted(request)
        if blocked is not None:
            return blocked
        return await handler(request)
