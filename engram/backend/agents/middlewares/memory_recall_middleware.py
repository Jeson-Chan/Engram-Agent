"""MemoryMiddleware — before_model 召回注入 + after_model 清除（Phase 1）。

承接 `design_docs/53-memory-l4-middleware-bootstrap.md` §4 Step 1 + 00 §9.1。

挂载位置：Sandbox 后，HelpRequest/ToolCall 前（记忆可引用 sandbox 结果，注入为
user message 不进 tool pairing）。
注入方式：per-call HumanMessage（保护 prompt caching，不进 system_prompt cache prefix）。
set_turn_id：before_model 注入，after_model 清除（traceability C）。

块 B 迁移：从 agents/memory/middleware.py 迁到 agents/middlewares/memory_recall_middleware.py，
与既有 18 个 middleware 同层治理。内容 1:1 搬迁，类名 MemoryMiddleware 保留。

INVARIANT：
- 记忆是 middleware，不进 leader agent 主体（00 D9）
- 不进 system prompt cache：per-call HumanMessage(hide_from_ui=True)（00 D10）
- set_turn_id 注入/清除：before_model 注入，after_model 清除
- recalled_memories 只存索引(id+score+strength)，不存全量内容
"""

from __future__ import annotations

import logging
from typing import Any

from langchain.agents.middleware.types import AgentMiddleware
from langchain_core.messages import HumanMessage
from langgraph.runtime import Runtime

from engram.backend.agents.memory.strategies.default.manager import set_turn_id
from engram.backend.agents.memory.types import MemoryQuery, RetrievalResult
from engram.backend.agents.state.types import ThreadState

logger = logging.getLogger(__name__)

# token 估算：1 token ≈ 4 字符（简化，精确需 tiktoken）
_CHARS_PER_TOKEN = 4

INJECTED_HUMAN_NAMES: frozenset[str] = frozenset({
    "memory_recall",
    "stall_detection",
    "loop_detection",
    "reflection",
    "todo_reminder",
    "tool_call_guidance",
    "skill_activation",
})


def _is_injected_message(msg: Any) -> bool:
    """Return True for middleware-injected HumanMessages hidden from UI."""
    kwargs = getattr(msg, "additional_kwargs", None)
    if isinstance(kwargs, dict) and kwargs.get("hide_from_ui"):
        return True
    name = getattr(msg, "name", None)
    return isinstance(name, str) and name in INJECTED_HUMAN_NAMES


def _config_value(key: str) -> Any:
    """从当前 LangGraph runnable config 读 configurable 值。

    E2E 缺陷 D 修复基础：LangGraph 官方契约要求用 get_config()（Runtime
    对象刻意不含 config）。不在 runnable 上下文（单测直调 middleware）时
    返 None——调用方回退 state/默认值。
    """
    try:
        from langgraph.config import get_config

        config = get_config()
    except RuntimeError:
        return None
    except Exception:
        return None
    configurable = config.get("configurable") if isinstance(config, dict) else None
    if not isinstance(configurable, dict):
        return None
    return configurable.get(key)


class MemoryMiddleware(AgentMiddleware):
    """记忆召回中间件（before_model recall + after_model 清除）。

    挂载位置：Sandbox 后，HelpRequest/ToolCall 前。
    注入方式：per-call HumanMessage（保护 prompt caching）。
    """

    state_schema = ThreadState

    def __init__(
        self,
        memory_provider: Any,
        *,
        enable_recall: bool = True,
        enable_extract: bool = False,
        token_budget: int = 2000,
    ) -> None:
        """初始化。

        Args:
            memory_provider: MemoryProvider（L3 DefaultMemoryProvider）
            enable_recall: before_model 召回开关（default 模式可选关）
            enable_extract: after_model 实时抽取开关（默认关，走 Phase 2 cron L5）
            token_budget: 召回注入 token 预算上限
        """
        self._provider = memory_provider
        self._enable_recall = enable_recall
        self._enable_extract = enable_extract
        self._token_budget = token_budget

    async def abefore_model(
        self, state: Any, runtime: Runtime
    ) -> dict[str, Any] | None:
        """before_model：召回 + 注入 per-call HumanMessage + set_turn_id 注入。

        1A 强化写回在 HybridRetriever.retrieve 内部完成（caller 不负责）。

        E2E 缺陷 C：召回带 user_id（config configurable 透传），跨用户
        记忆不注入当前对话。user_id 缺席（CLI 单用户）时不加过滤，兼容旧路径。
        """
        if not self._enable_recall:
            return None

        if self._already_recalled_this_turn(state):
            return None

        query = self._extract_query(state)
        if not query:
            return None

        # set_turn_id 注入（traceability C，Layer 2 manager operation_log.actor 取）
        turn_id = self._build_turn_id(state, runtime)
        set_turn_id(turn_id)

        # retrieve（L3 HybridRetriever，内部强化写回 1A + forgotten 过滤 3B
        # + 用户隔离过滤 C）。thread_id 不参与召回过滤（跨会话召回是特性）。
        user_id = self._current_user_id()
        results = self._provider.retriever().retrieve(MemoryQuery(
            text=query, user_id=user_id,
        ))
        if not results:
            set_turn_id(None)  # 无召回，清除 turn_id
            return None

        # token budget 裁剪 + 格式化；一条都放不下时不注入空外壳
        memories_text, kept = self._format_recall_with_kept(results, self._token_budget)
        if not kept:
            set_turn_id(None)
            return None

        self._emit_recall_event(kept)

        # 注入 per-call HumanMessage（保护 prompt caching，不进 system prompt）
        return {
            "messages": [
                HumanMessage(
                    content=memories_text,
                    name="memory_recall",
                    additional_kwargs={"hide_from_ui": True},
                )
            ],
            # recalled_memories 只存索引 (id + score + strength)，不存全量内容
            "recalled_memories": [
                {"id": r.trace.id, "score": r.score, "strength": r.strength}
                for r in kept
            ],
        }

    async def aafter_model(
        self, state: Any, runtime: Runtime
    ) -> dict[str, Any] | None:
        """after_model：清除 turn_id + 可选抽取（默认关，走 Phase 2 cron L5）。"""
        # 清除 turn_id（traceability C，无论 before_model 是否注入都清除）
        set_turn_id(None)

        if not self._enable_extract:
            return None

        # 可选轻量抽取（默认关，走 Phase 2 cron L5）
        # Layer 4 仅保留 hook，不实现抽取逻辑
        return None

    @staticmethod
    def _already_recalled_this_turn(state: Any) -> bool:
        """Skip duplicate recall within a single user turn (multi-step tool loops)."""
        messages = state.get("messages", []) or []
        for msg in reversed(messages):
            if not isinstance(msg, HumanMessage):
                continue
            if getattr(msg, "name", None) == "memory_recall":
                return True
            if not _is_injected_message(msg):
                return False
        return False

    def _extract_query(self, state: Any) -> str:
        """从最后一条真实 user message 提取 query（跳过内部注入消息）。"""
        messages = state.get("messages", []) or []
        # 从后往前找最后一条真实 HumanMessage
        for msg in reversed(messages):
            if isinstance(msg, HumanMessage) and not _is_injected_message(msg):
                content = msg.content
                if isinstance(content, str):
                    return content
                # content 可能是 list（multimodal），取第一段文本
                if isinstance(content, list) and content:
                    first = content[0]
                    if isinstance(first, dict) and "text" in first:
                        return str(first["text"])
                return str(content)
        return ""

    def _format_recall_with_kept(
        self, results: list[RetrievalResult], token_budget: int
    ) -> tuple[str, list[RetrievalResult]]:
        """Format recalled memories as <recalled_memories> XML within token_budget."""
        max_chars = max(0, int(token_budget)) * _CHARS_PER_TOKEN
        closing = "</recalled_memories>"
        sample_header = f'<recalled_memories count="{len(results)}">'
        if max_chars <= len(sample_header) + len(closing) + 2:
            return "", []

        body_lines: list[str] = []
        kept: list[RetrievalResult] = []
        current_len = len(sample_header) + 1 + len(closing)
        for r in results:
            short_id = str(r.trace.id)[:8]
            mtype = r.trace.type.value if hasattr(r.trace.type, "value") else str(r.trace.type)
            content = str(r.trace.content).replace("\n", " ").strip()
            line = (
                f"- [id={short_id} type={mtype} score={r.score:.2f} "
                f"strength={r.strength:.2f}] {content}"
            )
            if current_len + len(line) + 1 > max_chars:
                break
            body_lines.append(line)
            kept.append(r)
            current_len += len(line) + 1

        if not kept:
            return "", []
        header = f'<recalled_memories count="{len(kept)}">'
        return "\n".join([header, *body_lines, closing]), kept

    def _format_recall(self, results: list[RetrievalResult], token_budget: int) -> str:
        """格式化召回结果 + token budget 裁剪。"""
        text, _kept = self._format_recall_with_kept(results, token_budget)
        return text

    @staticmethod
    def _emit_recall_event(kept: list[RetrievalResult]) -> None:
        """Emit memory_recall custom stream event for TUI/CLI UI."""
        try:
            from langgraph.config import get_stream_writer

            writer = get_stream_writer()
        except Exception:
            return
        if not callable(writer):
            return
        try:
            memories = [
                {
                    "id": r.trace.id,
                    "type": (
                        r.trace.type.value
                        if hasattr(r.trace.type, "value")
                        else str(r.trace.type)
                    ),
                    "score": round(float(r.score), 3),
                    "similarity": round(float(r.similarity), 3),
                    "strength": round(float(r.strength), 3),
                    "content": str(r.trace.content),
                }
                for r in kept
            ]
            writer(
                {
                    "type": "memory_recall",
                    "content": f"Recalled {len(memories)} memories",
                    "memories": memories,
                }
            )
        except Exception:
            logger.debug("memory_recall custom stream emit failed", exc_info=True)

    def _build_turn_id(self, state: Any, runtime: Runtime) -> str:
        """构造 turn_id（traceability C，关联记忆操作到对话轮次）。

        E2E 缺陷 D：thread_id 从 langgraph get_config() 取真实值——
        LangGraph 的 Runtime 刻意不含 config（官方契约），旧代码读
        getattr(runtime, "config") 永远是 None，归属全部降级 unknown。
        """
        messages = state.get("messages", []) or []
        thread_id = _config_value("thread_id") or state.get("thread_id") or "unknown"
        return f"{thread_id}:turn:{len(messages)}"

    def _current_user_id(self) -> str | None:
        """当前用户（configurable.user_id 透传链，E2E 缺陷 C）。

        无 user_id（CLI 单用户路径）→ None = 召回不加用户过滤（兼容）。
        """
        return _config_value("user_id")
