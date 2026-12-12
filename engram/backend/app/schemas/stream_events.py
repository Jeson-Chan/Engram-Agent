"""共享流式事件结构与文本清洗辅助 — 供服务端 stream_service 与客户端 TUI/CLI 共用。"""

from __future__ import annotations

import re
from typing import Any, NotRequired, TypedDict


class _StreamEventBase(TypedDict):
    """流式事件标准化结构，供 TUI/CLI 消费渲染。"""

    type: str
    content: str
    tool_name: str | None
    tool_args: dict | None
    tool_result: str | None
    msg_id: str | None


class StreamEvent(_StreamEventBase, total=False):
    """budget_update 等扩展事件字段。"""

    budget: dict | None
    skills: list | None
    round: NotRequired[int | None]
    max_rounds: NotRequired[int | None]
    subagent_id: NotRequired[str | None]
    specialist: NotRequired[str | None]
    parent_subagent_id: NotRequired[str | None]
    goal: NotRequired[str | None]
    status: NotRequired[str | None]
    step: NotRequired[int | None]
    duration_seconds: NotRequired[float | None]
    memories: NotRequired[list[dict[str, Any]] | None]


def _strip_skills_leak(text: str) -> str:
    """渲染层兜底：从 answer 文本中剥离残留的 SkillSelector JSON 输出。"""
    if not text or '"skills"' not in text:
        return text
    text = re.sub(r'```(?:json)?\s*\n?\{"skills"\s*:.*?\}\s*\n?```\s*', "", text, flags=re.DOTALL)
    text = re.sub(r'\{"skills"\s*:\s*\[.*?\]\}\s*', "", text, flags=re.DOTALL)
    return text.strip()
