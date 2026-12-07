from __future__ import annotations

import logging
import re
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage

from engram.backend.agents.reporting.result import ReportResult

logger = logging.getLogger(__name__)

_MAX_OBS_LINE_CHARS = 240
_MAX_SYNTH_OBS = 20
_MAX_SYNTH_TURNS = 12
_MAX_SYNTH_SOURCES = 20


def _clean_single_line(text: Any, limit: int = _MAX_OBS_LINE_CHARS) -> str:
    """Collapse newlines/whitespace into a single line and truncate cleanly."""
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 3)].rstrip() + "..."


def _extract_msg_text(msg: Any) -> str:
    content = getattr(msg, "content", None)
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = [
            item["text"] if isinstance(item, dict) and "text" in item else str(item)
            for item in content
            if item
        ]
        return "".join(parts).strip()
    return str(content).strip() if content else ""


def synthesize_report_with_llm(llm: Any, state: dict[str, Any]) -> str | None:
    """Use an LLM to synthesize a clean structured Markdown report from thread state."""
    if llm is None or not callable(getattr(llm, "invoke", None)):
        return None

    question = (
        state.get("research_question")
        or state.get("user_input")
        or "Research Report"
    )
    observations = list(state.get("observations") or [])[:_MAX_SYNTH_OBS]
    messages = list(state.get("messages") or [])
    raw_sources = list(state.get("sources") or [])

    turns: list[str] = []
    for msg in messages:
        type_name = type(msg).__name__
        if "Tool" in type_name or "System" in type_name:
            continue
        if getattr(msg, "name", None) in {
            "memory_recall",
            "loop_detection",
            "tool_failure_summary",
            "round_budget",
        }:
            continue
        text = _extract_msg_text(msg)
        if not text:
            continue
        role = "User" if "Human" in type_name else "Assistant"
        turns.append(f"- **{role}**: {_clean_single_line(text, 600)}")
    turns = turns[-_MAX_SYNTH_TURNS:]

    if not observations and not turns:
        return None

    obs_lines = [
        f"- {_clean_single_line(_field(obs, 'content'), 500)}"
        for obs in observations
        if _field(obs, "content")
    ]

    dedup_sources: list[str] = []
    seen_urls: set[str] = set()
    for src in raw_sources:
        url = str(_field(src, "url") or "").strip()
        title = str(_field(src, "title") or url or "Source").strip()
        key = url or title
        if not key or key in seen_urls:
            continue
        seen_urls.add(key)
        if url:
            dedup_sources.append(f"- [{title}]({url})")
        else:
            dedup_sources.append(f"- {title}")
        if len(dedup_sources) >= _MAX_SYNTH_SOURCES:
            break

    prompt_parts = [f"# Topic / Question\n{question}"]
    if turns:
        prompt_parts.append("# Key Conversation Turns\n" + "\n".join(turns))
    if obs_lines:
        prompt_parts.append("# Collected Observations\n" + "\n".join(obs_lines))
    if dedup_sources:
        prompt_parts.append("# Deduplicated Sources\n" + "\n".join(dedup_sources))
    prompt_parts.append(
        "Synthesize the above into a clean, concise, well-structured Markdown report "
        "with a clear `# Title`, `## Summary` (concise bullet points), `## Key Findings`, "
        "and `## Sources` (if sources exist). Use only grounded facts."
    )

    try:
        resp = llm.invoke(
            [
                SystemMessage(
                    content=(
                        "You are an expert technical report writer. Output clean, "
                        "well-structured Markdown without fabricated claims or raw tool dumps."
                    )
                ),
                HumanMessage(content="\n\n".join(prompt_parts)),
            ],
            config={"tags": ["internal_llm"]},
        )
        text = _extract_msg_text(resp)
        return text if text else None
    except Exception as exc:
        logger.warning("synthesize_report_with_llm failed: %s", exc)
        return None


def extract_report_summary(
    final_report: str,
    *,
    topic: str | None = None,
    source_count: int | None = None,
) -> dict[str, Any]:
    """Extract structured summary metadata from a Markdown report."""
    text = final_report or ""
    lines = text.splitlines()

    title = (topic or "").strip()
    sections: list[str] = []
    bullets: list[str] = []
    in_sources = False

    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped.startswith("# ") and not stripped.startswith("## "):
            h1 = stripped[2:].strip()
            if h1 and (not title or stripped.startswith("# ")):
                title = h1
                in_sources = False
                continue
        if stripped.startswith("## "):
            heading = stripped[3:].strip()
            if heading:
                if len(sections) < 6:
                    sections.append(heading)
                in_sources = heading.lower() in {"sources", "references", "来源", "参考来源"}
            continue
        if not in_sources and len(bullets) < 4:
            if stripped.startswith(("- ", "* ")):
                item = _clean_single_line(stripped[2:], 120)
                if item:
                    bullets.append(item)
            elif re.match(r"^\d+\.\s+", stripped):
                item = _clean_single_line(re.sub(r"^\d+\.\s+", "", stripped), 120)
                if item:
                    bullets.append(item)

    if not bullets:
        for raw_line in lines:
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            item = _clean_single_line(stripped, 120)
            if item:
                bullets.append(item)
                if len(bullets) >= 4:
                    break

    if not title:
        title = "Research Report"

    if source_count is not None:
        resolved_sources = int(source_count)
    else:
        urls = set(re.findall(r"https?://[^\s\)\]>]+", text))
        resolved_sources = len(urls)

    return {
        "title": title,
        "summary_bullets": bullets[:4],
        "sections": sections[:6],
        "char_count": len(text),
        "line_count": len(lines) if text else 0,
        "source_count": resolved_sources,
    }


class MarkdownReporter:
    def generate_report(self, thread_state: dict[str, Any], run_context: Any) -> ReportResult:
        question = (
            thread_state.get("research_question")
            or thread_state.get("user_input")
            or "Research report"
        )
        observations = thread_state.get("observations", [])
        sources = thread_state.get("sources", [])
        final_report_field = thread_state.get("final_report")

        # 三级 fallback 优先级：
        # ① final_report 字段（ReportMiddleware 已合成完整报告，最优）
        # ② 渲染 observations/sources（结构化兜底，ReportMiddleware 未跑但有证据）
        # ③ _last_ai_message（无证据：fast 模式 / 单轮对话，保留旧行为）
        if final_report_field:
            final_report = final_report_field
        elif observations:
            final_report = _render_structured(question, observations, sources)
        else:
            ai_answer = _last_ai_message(thread_state)
            body = ai_answer or "No answer collected."
            final_report = f"# {question}\n\n{body}"

        # F1: report.generated 事件仅由 agent.py（LeaderAgent.run）发出，reporter 只产文本。
        return ReportResult(final_report=final_report)


def _render_structured(question: str, observations: list[Any], sources: list[Any]) -> str:
    """Tier 2 兜底：把 observations + sources 渲染成结构化 Markdown。"""
    lines = [f"# {question}", "", "## Summary", _summary(observations, ""), "", "## Findings"]
    if observations:
        lines.extend(
            f"- {_clean_single_line(_field(obs, 'content'), _MAX_OBS_LINE_CHARS)}"
            for obs in observations
        )
    else:
        lines.append("- No observations collected.")
    lines += ["", "## Sources"]
    if sources:
        lines.extend(
            f"- [{_field(src, 'title') or _field(src, 'url')}]({_field(src, 'url')})"
            for src in sources
        )
    else:
        lines.append("- No sources.")
    return "\n".join(lines)


def _last_ai_message(thread_state: dict[str, Any]) -> str:
    messages = thread_state.get("messages", [])
    for msg in reversed(messages):
        content = getattr(msg, "content", None)
        type_name = type(msg).__name__
        if content and "AI" in type_name:
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                parts = [
                    item["text"] if isinstance(item, dict) and "text" in item else str(item)
                    for item in content
                    if item
                ]
                return "".join(parts)
    return ""


def _summary(observations: list[Any], ai_answer: str) -> str:
    if observations:
        return _clean_single_line(_field(observations[0], "content"), _MAX_OBS_LINE_CHARS)
    if ai_answer:
        return _clean_single_line(ai_answer, _MAX_OBS_LINE_CHARS)
    return "No evidence collected yet."


def _field(item: Any, name: str) -> Any:
    if isinstance(item, dict):
        return item.get(name)
    return getattr(item, name, None)
