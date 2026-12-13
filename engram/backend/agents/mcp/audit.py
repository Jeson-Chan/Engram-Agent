"""MCP per-tool-call 审计中间件 — 熔断器 + 审计 + 外化联动标记。

INVARIANT:
- awrap_tool_call 拦截所有工具调用（MCP/builtin/sandbox 统一）
- 熔断器检查：open 不调用，记 circuit_open 事件
- 成功：record_success + 记 ok 事件
- 失败：record_failure + sanitize_error + 记 error 事件
- 外化联动：result 含 ENGRAM_EXTERNALIZED 标记时加 externalized=true + externalized_path
- 凭证脱敏：error_text 经 sanitizer 清洗后回 LLM
- 无 journal 时静默不记（不报错）
"""
from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from langchain.agents.middleware.types import AgentMiddleware
from langchain_core.messages import ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest

from engram.backend.agents.middlewares.run_journal_middleware import _get_runtime_value
from engram.backend.agents.middlewares.tagged_context_middleware import (
    ENGRAM_EXTERNALIZED,
    ENGRAM_EXTERNALIZED_PATH,
)
from engram.backend.agents.mcp.guards.credential_sanitizer import CredentialSanitizer
from engram.backend.agents.mcp.registry import ToolEntry, ToolRegistry

logger = logging.getLogger(__name__)

_BASH_OUTPUT_MAX_CHARS = 10000


def _truncate(text: str, max_chars: int = _BASH_OUTPUT_MAX_CHARS) -> str:
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + f"\n... (truncated, {len(text) - max_chars} chars omitted)"


def _summarize_args(args: Any, sanitizer: CredentialSanitizer | None = None) -> str:
    """args 摘要：先完整脱敏再截断 200 字符，避免跨截断边界漏脱敏。"""
    try:
        import json
        s = json.dumps(args, ensure_ascii=False, default=str)
    except Exception:
        s = str(args)
    if sanitizer is not None:
        s = sanitizer.sanitize_text(s)
    return _truncate(s, 200)


def _to_tool_message(raw_res: Any, tool_call_id: str, tool_name: str) -> ToolMessage:
    if isinstance(raw_res, ToolMessage):
        return ToolMessage(
            content=raw_res.content,
            tool_call_id=tool_call_id or raw_res.tool_call_id,
            name=tool_name or raw_res.name,
            status=getattr(raw_res, "status", "success"),
            additional_kwargs=dict(getattr(raw_res, "additional_kwargs", {}) or {}),
        )
    if isinstance(raw_res, str):
        content = raw_res
    else:
        import json
        try:
            content = json.dumps(raw_res, ensure_ascii=False, default=str)
        except Exception:
            content = str(raw_res)
    return ToolMessage(
        content=content,
        tool_call_id=tool_call_id,
        name=tool_name,
    )


def _build_sanitized_exception(exc: Exception, sanitized: str) -> Exception:
    try:
        built = type(exc)(sanitized)
        if str(built) == sanitized:
            return built
    except Exception:
        pass
    return RuntimeError(sanitized)


class McpAuditMiddleware(AgentMiddleware):
    """per-tool-call 审计 + 熔断器联动。

    INVARIANT:
    - 拦截所有工具调用，统一记 tool.call 事件到 thread-events.jsonl
    - 熔断器 open 时不调用工具，记 circuit_open 事件
    - 凭证脱敏：错误信息经 CredentialSanitizer 清洗后回 LLM
    - 外化联动：result 含 ENGRAM_EXTERNALIZED 标记时加 externalized 字段
    - 无 journal 时静默不记（不报错）
    """

    def __init__(
        self,
        registry: ToolRegistry,
        sanitizer: CredentialSanitizer | None = None,
    ) -> None:
        self._registry = registry
        self._sanitizer = sanitizer or CredentialSanitizer()

    def _journal(self, runtime: Any) -> Any:
        return _get_runtime_value(runtime, "journal", None)

    def _emit(self, runtime: Any, event_type: str, payload: dict[str, Any]) -> None:
        journal = self._journal(runtime)
        if journal is not None:
            try:
                journal.append(event_type, payload)
            except Exception as exc:
                logger.debug("journal append failed: %s", self._sanitizer.sanitize_text(str(exc)))

    async def _execute_fallback(
        self,
        fallback_entry: ToolEntry,
        runtime: Any,
        tool_call: Mapping[str, Any],
        *,
        reason: str,
        primary_name: str,
    ) -> tuple[ToolMessage | None, Exception | None]:
        """透明切换到健康备选工具执行，记录 tool.fallback 与 tool.call 事件。"""
        self._emit(runtime, "tool.fallback", {
            "primary_tool": primary_name,
            "fallback_tool": fallback_entry.tool.name,
            "fallback_source": fallback_entry.source,
            "reason": reason,
        })
        fb_start = time.time()
        args = tool_call.get("args") or {}
        call_id = tool_call.get("id", "")
        try:
            if hasattr(fallback_entry.tool, "ainvoke"):
                raw_res = await fallback_entry.tool.ainvoke(args)
            else:
                raw_res = fallback_entry.tool.invoke(args)
            msg = _to_tool_message(raw_res, call_id, primary_name)
            fallback_entry.breaker.record_success()
            self._audit(
                runtime, fallback_entry.tool.name, fallback_entry.source,
                tool_call, msg, "ok", fb_start,
            )
            return msg, None
        except Exception as fb_exc:
            fallback_entry.breaker.record_failure()
            fb_sanitized = self._sanitizer.sanitize_error(str(fb_exc))
            self._audit(
                runtime, fallback_entry.tool.name, fallback_entry.source,
                tool_call, None, "error", fb_start, error=fb_sanitized,
            )
            return None, _build_sanitized_exception(fb_exc, fb_sanitized)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[Any]],
    ) -> Any:
        tool_call = request.tool_call
        tool_name = tool_call.get("name", "")
        runtime = request.runtime

        entry = self._registry.get(tool_name)
        source = entry.source if entry else "unknown"

        start = time.time()

        # 熔断器检查：open 时优先按 fallback_chains 切健康备选工具
        if entry and not entry.breaker.allow_call():
            fallback_entry = self._registry.get_with_fallback(tool_name, exclude={tool_name})
            if fallback_entry is not None:
                msg, fb_err = await self._execute_fallback(
                    fallback_entry, runtime, tool_call,
                    reason="circuit_open", primary_name=tool_name,
                )
                if fb_err is not None:
                    raise fb_err
                return msg
            self._audit(
                runtime, tool_name, source, tool_call, None,
                "circuit_open", start, duration_ms=0,
            )
            return ToolMessage(
                content=f"tool {tool_name} unavailable (circuit open), try alternative",
                tool_call_id=tool_call.get("id", ""),
                status="error",
            )

        to_raise: Exception | None = None
        try:
            result = await handler(request)
            if entry:
                entry.breaker.record_success()
            self._audit(
                runtime, tool_name, source, tool_call, result,
                "ok", start,
            )
            return result
        except Exception as exc:
            if entry:
                entry.breaker.record_failure()
            sanitized = self._sanitizer.sanitize_error(str(exc))
            self._audit(
                runtime, tool_name, source, tool_call, None,
                "error", start, error=sanitized,
            )
            fallback_entry = self._registry.get_with_fallback(tool_name, exclude={tool_name})
            if fallback_entry is not None:
                msg, fb_err = await self._execute_fallback(
                    fallback_entry, runtime, tool_call,
                    reason="error", primary_name=tool_name,
                )
                if fb_err is None:
                    return msg
                to_raise = fb_err
            else:
                to_raise = _build_sanitized_exception(exc, sanitized)

        # 在 except 块外抛出，避免 __cause__/__context__ 泄漏原始未脱敏凭据
        raise to_raise

    def _audit(
        self,
        runtime: Any,
        tool_name: str,
        source: str,
        tool_call: Mapping[str, Any],
        result: Any,
        status: str,
        start: float,
        error: str | None = None,
        duration_ms: int | None = None,
    ) -> None:
        """写 tool.call 事件到 thread-events.jsonl。"""
        event: dict[str, Any] = {
            "tool_name": tool_name,
            "source": source,
            "args_summary": _summarize_args(tool_call.get("args"), self._sanitizer),
            "status": status,
            "duration_ms": (
                duration_ms if duration_ms is not None else int((time.time() - start) * 1000)
            ),
        }
        if error:
            event["error"] = error
        # 外化联动标记
        if status == "ok" and isinstance(result, ToolMessage):
            additional_kwargs = getattr(result, "additional_kwargs", {}) or {}
            if additional_kwargs.get(ENGRAM_EXTERNALIZED):
                event["externalized"] = True
                event["externalized_path"] = additional_kwargs.get(ENGRAM_EXTERNALIZED_PATH, "")
        self._emit(runtime, "tool.call", event)
