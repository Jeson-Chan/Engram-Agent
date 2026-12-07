"""save_memory builtin tool — allow the agent to explicitly persist durable memories."""

from __future__ import annotations

import logging
from typing import Any, Literal

from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field

from engram.backend.agents.memory.schema import MemoryType

logger = logging.getLogger(__name__)


class SaveMemoryInput(BaseModel):
    """Input schema for the save_memory tool."""

    content: str = Field(
        description="Concise factual summary of the preference, fact, or procedure to remember.",
    )
    memory_type: Literal["episodic", "semantic", "procedural"] = Field(
        default="episodic",
        description="Memory category: episodic (events), semantic (facts/preferences), or procedural (workflows).",
    )
    importance: float = Field(
        default=0.7,
        description="Importance score between 0.0 and 1.0 (default 0.7).",
    )


def _read_runtime_ids() -> tuple[str, str]:
    """Read (user_id, thread_id) from LangGraph configurable context with safe defaults."""
    user_id = "default-user"
    thread_id = "unknown"
    try:
        from langgraph.config import get_config

        cfg = get_config()
        if isinstance(cfg, dict):
            configurable = cfg.get("configurable")
            if isinstance(configurable, dict):
                raw_user_id = configurable.get("user_id")
                if raw_user_id:
                    user_id = str(raw_user_id)
                raw_thread_id = configurable.get("thread_id")
                if raw_thread_id:
                    thread_id = str(raw_thread_id)
    except Exception:
        pass
    return user_id, thread_id


def make_save_memory_tool(memory_provider: Any) -> BaseTool:
    """Create a StructuredTool bound to memory_provider for explicit agent memory writes."""

    def save_memory(
        content: str,
        memory_type: Literal["episodic", "semantic", "procedural"] = "episodic",
        importance: float = 0.7,
    ) -> str:
        cleaned = (content or "").strip()
        if not cleaned:
            return "Skipped: memory content must not be empty."

        user_id, thread_id = _read_runtime_ids()
        clamped_importance = max(0.0, min(1.0, float(importance)))
        mem_type = MemoryType(memory_type)

        trace = memory_provider.manager().encode(
            content=cleaned,
            type=mem_type,
            importance=clamped_importance,
            source=f"agent:{thread_id}",
            metadata={"user_id": user_id, "thread_id": thread_id},
        )
        preview = cleaned[:80] + ("..." if len(cleaned) > 80 else "")
        return f"Saved {mem_type.value} memory (id={trace.id}): {preview}"

    return StructuredTool.from_function(
        func=save_memory,
        name="save_memory",
        description=(
            "Persist an important fact, user preference, decision, or reusable procedure to long-term memory. "
            "Use when the user asks you to remember something or shares durable facts/preferences."
        ),
        args_schema=SaveMemoryInput,
    )
