"""渠道无关的报告生成服务 — 从 thread 累积 state 合成报告 + 保存 artifact。

CLI/API/IM 均可调用 generate_report_from_thread，各自负责 presentation（console/HTTP/IM）。
报告生成逻辑（graph.get_state + reporter 合成 + artifact 保存）集中在 reporting 层，
不耦合具体交互渠道。

依赖方向：agents 层不 import app 层，故用 Protocol 描述 runtime 形状（AppRuntime 结构性满足）。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from engram.backend.agents.reporting.markdown_reporter import (
    extract_report_summary,
    synthesize_report_with_llm,
)


@dataclass
class ReportArtifact:
    """报告生成结果。渠道无关。"""

    final_report: str
    artifact_path: str | None
    title: str = ""
    summary_bullets: list[str] = field(default_factory=list)
    sections: list[str] = field(default_factory=list)
    char_count: int = 0
    source_count: int = 0


class _ReportRuntime(Protocol):
    """generate_report_from_thread 需要的 runtime 形状。AppRuntime 结构性满足。"""

    leader_agent: Any  # 含 .graph
    thread_id: str
    capability_registry: Any  # 含 get_reporter / get_artifact_store
    thread_dir: Path
    config: Any  # 含 .reporting.save_artifact


def _resolve_report_llm(registry: Any) -> Any | None:
    if registry is None or not hasattr(registry, "get_model"):
        return None
    for role in ("reporter", "researcher"):
        try:
            llm = registry.get_model(role)
            if llm is not None and callable(getattr(llm, "invoke", None)):
                return llm
        except Exception:
            continue
    return None


def _build_report_text(runtime: _ReportRuntime, state: dict[str, Any]) -> str:
    if not state.get("final_report") and (state.get("observations") or state.get("messages")):
        llm = _resolve_report_llm(getattr(runtime, "capability_registry", None))
        if llm is not None:
            synthesized = synthesize_report_with_llm(llm, state)
            if synthesized:
                return synthesized
    reporter = runtime.capability_registry.get_reporter()
    return reporter.generate_report(state, run_context=None).final_report


def generate_report_from_thread(
    runtime: _ReportRuntime,
    topic: str | None = None,
) -> ReportArtifact:
    """从 thread 累积 state 合成报告 + 保存 artifact。

    1. graph.get_state({"configurable":{"thread_id":runtime.thread_id}}) 取 checkpointer 累积 state
    2. topic 非空 → 覆盖 state["research_question"]
    3. 有 observations/messages 且无 final_report 时尝试 LLM 合成；失败回退 reporter.generate_report
    4. save_artifact → artifact_store.save_artifact(...)
    """
    config = {"configurable": {"thread_id": runtime.thread_id}}
    snapshot = runtime.leader_agent.graph.get_state(config)
    state: dict[str, Any] = (
        dict(snapshot.values) if snapshot and snapshot.values else {}
    )
    if topic:
        state["research_question"] = topic

    final_report = _build_report_text(runtime, state)
    raw_sources = state.get("sources") or []
    summary = extract_report_summary(
        final_report,
        topic=topic,
        source_count=len(raw_sources) if raw_sources else None,
    )

    artifact_path: str | None = None
    if runtime.config.reporting.save_artifact:
        artifact = runtime.capability_registry.get_artifact_store().save_artifact(
            content=final_report,
            output_dir=runtime.thread_dir,
            title=topic or summary["title"] or "Report",
            filename="report.md",
            metadata={"mode": "default", "topic": topic or ""},
        )
        artifact_path = artifact.path
    return ReportArtifact(
        final_report=final_report,
        artifact_path=artifact_path,
        title=summary["title"],
        summary_bullets=summary["summary_bullets"],
        sections=summary["sections"],
        char_count=summary["char_count"],
        source_count=summary["source_count"],
    )


async def agenerate_report_from_thread(
    runtime: _ReportRuntime,
    topic: str | None = None,
    *,
    thread_id: str | None = None,
    thread_dir: Path | None = None,
) -> ReportArtifact:
    """异步版报告合成（Gateway 专用）：绑定显式 thread_id/thread_dir，支持异步 checkpointer。"""
    resolved_thread_id = thread_id or runtime.thread_id
    resolved_dir = thread_dir or runtime.thread_dir
    config = {"configurable": {"thread_id": resolved_thread_id}}
    graph = runtime.leader_agent.graph

    if hasattr(graph, "aget_state"):
        snapshot = await graph.aget_state(config)
    else:
        snapshot = await asyncio.to_thread(graph.get_state, config)

    state: dict[str, Any] = (
        dict(snapshot.values) if snapshot and snapshot.values else {}
    )
    if topic:
        state["research_question"] = topic

    final_report = await asyncio.to_thread(_build_report_text, runtime, state)
    raw_sources = state.get("sources") or []
    summary = extract_report_summary(
        final_report,
        topic=topic,
        source_count=len(raw_sources) if raw_sources else None,
    )

    artifact_path: str | None = None
    save_artifact = bool(
        getattr(getattr(getattr(runtime, "config", None), "reporting", None), "save_artifact", False)
    )
    if save_artifact:
        artifact = await asyncio.to_thread(
            runtime.capability_registry.get_artifact_store().save_artifact,
            content=final_report,
            output_dir=resolved_dir,
            title=topic or summary["title"] or "Report",
            filename="report.md",
            metadata={"mode": "default", "topic": topic or ""},
        )
        artifact_path = artifact.path
    return ReportArtifact(
        final_report=final_report,
        artifact_path=artifact_path,
        title=summary["title"],
        summary_bullets=summary["summary_bullets"],
        sections=summary["sections"],
        char_count=summary["char_count"],
        source_count=summary["source_count"],
    )
