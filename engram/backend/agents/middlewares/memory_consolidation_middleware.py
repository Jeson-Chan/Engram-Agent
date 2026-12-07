"""MemoryConsolidationMiddleware — aafter_model 每 N 轮非阻塞触发沉淀（L5）。

承接 `design_docs/54` §4 Step C2。

挂载位置：MemoryMiddleware 后（召回在前，沉淀在后）。
不阻塞：submit 后立即 return None。
不抽取全量历史：取最近 N*2 条 messages（N 轮 ≈ 2N messages）。

INVARIANT：
- 仅 aafter_model 触发（abefore_model no-op）
- turn_count % N == 0 才触发（非 N 不 submit）
- submit 后立即 return None（worker 异步处理）
- messages 截断最近 N*2 条（避免 token 爆炸）
"""
from __future__ import annotations

import logging
import threading
from typing import Any

from langchain.agents.middleware.types import AgentMiddleware
from langchain_core.messages import HumanMessage
from langgraph.runtime import Runtime

from engram.backend.agents.middlewares.memory_recall_middleware import _config_value
from engram.backend.agents.memory.worker import MemoryTask, MemoryWorker
from engram.backend.agents.state.types import ThreadState

logger = logging.getLogger(__name__)

_INJECTED_HUMAN_NAMES = frozenset({
    "memory_recall",
    "loop_detection",
    "tool_failure_summary",
    "round_budget",
})
_MAX_SUBMITTED_TURNS = 512


class MemoryConsolidationMiddleware(AgentMiddleware):
    """自动沉淀中间件：aafter_model 每 N 轮丢任务到 worker。

    挂载位置：MemoryMiddleware 后（召回在前，沉淀在后）。
    不阻塞：submit 后立即 return None。
    """

    state_schema = ThreadState

    def __init__(
        self,
        worker: MemoryWorker,
        *,
        trigger_every_n_turns: int = 3,
    ) -> None:
        self._worker = worker
        self._n = max(1, trigger_every_n_turns)
        self._submitted_turns: dict[tuple[str, int], bool] = {}
        self._submitted_lock = threading.Lock()

    async def abefore_model(
        self, state: Any, runtime: Runtime
    ) -> dict[str, Any] | None:
        return None  # 沉淀只在 after_model

    async def aafter_model(
        self, state: Any, runtime: Runtime
    ) -> dict[str, Any] | None:
        messages = state.get("messages", []) or []
        if not messages:
            return None
        last_msg = messages[-1]
        if getattr(last_msg, "tool_calls", None):
            return None

        # turn_count 只算真实用户 HumanMessage，排除系统注入消息
        user_turn_count = sum(
            1
            for m in messages
            if isinstance(m, HumanMessage)
            and getattr(m, "name", None) not in _INJECTED_HUMAN_NAMES
        )
        if user_turn_count == 0 or user_turn_count % self._n != 0:
            return None

        # E2E 缺陷 D：thread_id 从 langgraph get_config() 取真实值（Runtime
        # 刻意不含 config，旧 getattr(runtime, "config") 永远 None → unknown）
        thread_id = str(
            _config_value("thread_id") or state.get("thread_id") or "unknown"
        )
        turn_key = (thread_id, user_turn_count)
        with self._submitted_lock:
            if turn_key in self._submitted_turns:
                return None
            if len(self._submitted_turns) >= _MAX_SUBMITTED_TURNS:
                oldest = next(iter(self._submitted_turns))
                self._submitted_turns.pop(oldest, None)
            self._submitted_turns[turn_key] = True

        # 取最近 N*2 条（N 轮 ≈ 2N messages，避免 token 爆炸）
        recent = messages[-(self._n * 2):]
        # E2E 缺陷 C：user_id 透传到 MemoryTask → encode 归属 + 分区列
        user_id = _config_value("user_id")
        task = MemoryTask(
            thread_id=thread_id, messages=recent,
            turn_count=user_turn_count, user_id=user_id,
        )
        self._worker.submit(task)
        logger.debug(
            f"MemoryConsolidationMiddleware submitted task: "
            f"thread={thread_id} user={user_id} turn={user_turn_count}"
        )
        return None
