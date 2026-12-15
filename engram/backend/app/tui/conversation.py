"""ConversationLog — 可滚动对话区 Widget（textual RichLog）。

渲染 StreamEvent → rich renderable，写入 RichLog 自动滚动。
"""

from __future__ import annotations

import time
from typing import Any

from rich.box import Box
from rich.markdown import Markdown
from rich.panel import Panel
from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual import events
from textual.geometry import Offset
from textual.selection import Selection
from textual.strip import Strip
from textual.widgets import RichLog

from engram.backend.app.i18n import t
from engram.backend.app.schemas.stream_events import StreamEvent
from engram.backend.app.tui import theme


def _truncate_args(args: dict | None) -> str:
    if not args:
        return ""
    items = [f"{k}={str(v)[:50]}" for k, v in args.items() if k != "type"]
    return ", ".join(items)[:120]


def _result_summary(result: str | None) -> str:
    if not result:
        return "ok"
    if len(result) <= 80:
        return result
    return result[:77] + "..."

# 仅左侧重竖条的 box——Industrial Brutalism 混凝土底 + 安全橙重型左框线（┃）。
_LEFT_BAR = Box(
    "┃   \n"
    "┃   \n"
    "┃   \n"
    "┃   \n"
    "┃   \n"
    "┃   \n"
    "┃   \n"
    "┃   \n"
)


def _tool_style(tool_name: str) -> str:
    """Industrial Brutalism uniform amber highlight for all runtime tools."""
    return theme.ACCENT_WARN


class ConversationLog(RichLog):
    """对话区——接收 StreamEvent 并渲染为 rich renderable，自动滚动。

    state 字段与 ``StreamRenderer.state`` 对齐，供 Ctrl+E 详情抽屉读取。
    """

    can_focus = False
    """不可聚焦——RichLog 默认可聚焦，鼠标点击对话区会触发 Textual 内置
    ``:focus`` 态的背景高亮蒙版（tint），且该蒙版覆盖范围和底部 InputBox
    的矩形边界不对齐，视觉上像"错位的灰色蒙版"。对话区只用于展示/滚动，
    不需要键盘焦点，直接禁用 focus 从根源上消除这块蒙版。
    """

    DEFAULT_CSS = f"""
    ConversationLog {{
        height: 1fr;
        background: {theme.BG};
        border: none;
        padding: 0 2;
        scrollbar-size: 0 0;
    }}
    """


    def __init__(self) -> None:
        super().__init__(markup=True, auto_scroll=True)
        self._drag_start: Offset | None = None
        self._dragging: bool = False
        self.state: dict[str, Any] = {
            "full_answer": "",
            "tool_results": [],
            "recalled_memories": [],
            "thinking_log": [],
            "_thinking_t0": None,
            "_thinking_buffer": "",
            "round_t0": None,
            "model": None,
            "_round_active": False,
        }

    def render_banner(self, banner_text: Text) -> None:
        """启动时渲染 Logo banner。"""
        self.write(banner_text)
        self.write("")

    def render_user_input(self, text: str) -> None:
        """用户输入——全宽左竖条填充卡片。"""
        self._flush_thinking()
        self.write(Panel(
            Text(text, style=theme.TEXT_PRIMARY),
            box=_LEFT_BAR,
            border_style=theme.ACCENT_USER,
            style=f"on {theme.SURFACE}",
            padding=(0, 2),
            expand=True,
        ))
        self.write("")

    def render_history(self, messages: list) -> None:
        """历史消息回放（会话切换，支持 Gateway MessageView dict 与 LangChain BaseMessage）。

        与实时渲染同款视觉语言：用户 → 左竖条卡片；AI → Markdown。
        """
        for msg in messages:
            if isinstance(msg, dict):
                role = str(msg.get("role", "")).lower()
                raw_content = msg.get("content", "")
                content = raw_content if isinstance(raw_content, str) else str(raw_content or "")
                if not content:
                    continue
                if role in ("user", "human"):
                    self.render_user_input(content)
                elif role in ("assistant", "ai"):
                    self.write(Markdown(content))
                    self.write("")
                continue

            cls_name = msg.__class__.__name__
            content = msg.content if isinstance(msg.content, str) else str(msg.content or "")
            if not content:
                continue
            if cls_name == "HumanMessage":
                self.render_user_input(content)
            elif cls_name in ("AIMessage", "AIMessageChunk"):
                self.write(Markdown(content))
                self.write("")

    def render_event(self, event: StreamEvent | dict[str, Any]) -> None:
        """StreamEvent → rich renderable，写入 RichLog。"""
        etype = event["type"]

        # budget_update / subagent_progress：不渲染到对话区（由 App 更新状态栏或 #exec-panel）
        if etype in ("budget_update", "subagent_progress"):
            return

        # 新轮首个事件时清上一轮 state
        if not self.state["_round_active"]:
            self.state["full_answer"] = ""
            self.state["tool_results"] = []
            self.state["recalled_memories"] = []
            self.state["thinking_log"] = []
            self.state["_round_active"] = True

        # 从 thinking 切到其他事件时 flush
        if etype != "thinking" and self.state["_thinking_t0"] is not None:
            self._flush_thinking()

        if etype == "thinking":
            self._render_thinking(event)
        elif etype == "answer":
            self._render_answer(event)
        elif etype == "tool_start":
            self._render_tool_start(event)
        elif etype == "tool_end":
            self._render_tool_end(event)
        elif etype == "skill_active":
            self._render_skill_active(event)
        elif etype == "memory_recall":
            self._render_memory_recall(event)
        elif etype == "steer_injected":
            # real-steer：插话已注入下一模型步
            self.write(Text(
                f"  ↳ {t('conv.steer_injected', content=str(event.get('content', ''))[:80])}",
                style=theme.TEXT_DIM,
            ))
        elif etype == "done":
            self._render_done()
        elif etype == "error":
            self._render_error(event)
        elif etype == "compaction_start":
            self.write(Text(
                t("conv.compaction_triggered", tool=event.get("tool_name", "")),
                style=theme.TEXT_DIM,
            ))
        elif etype == "compaction_progress":
            self.write(Text(f"  {event['content']}", style=theme.TEXT_DIM))
        elif etype == "compaction_end":
            saved = event.get("tool_result") or ""
            self.write(Text(
                t("conv.compaction_done", content=event["content"], saved=saved),
                style=theme.TEXT_DIM,
            ))
        elif etype == "subagent_start":
            self._render_subagent_start(event)
        elif etype == "subagent_end":
            self._render_subagent_end(event)

    def _render_thinking(self, event: StreamEvent | dict[str, Any]) -> None:
        """thinking——仅累积 buffer，不实时输出。与 CLI StreamRenderer 一致：
        段落结束（_flush_thinking）才打一行 ``+ Thought: Xms`` 摘要，原文供 Ctrl+E 抽屉查看。
        """
        content = event["content"]
        if not content:
            return
        if self.state["_thinking_t0"] is None:
            self.state["_thinking_t0"] = time.monotonic()
        self.state["_thinking_buffer"] += content

    def _flush_thinking(self) -> None:
        """thinking 段落收尾——打一行 ``+ Thought: Xms`` 摘要 + 记录 thinking_log。"""
        t0 = self.state["_thinking_t0"]
        if t0 is None:
            return
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        text = self.state["_thinking_buffer"]
        self.write(Text(f"+ {t('conv.thought')}: {elapsed_ms}ms", style=theme.ACCENT_THOUGHT))
        self.state["thinking_log"].append({"ms": elapsed_ms, "text": text})
        self.state["_thinking_t0"] = None
        self.state["_thinking_buffer"] = ""

    def _render_answer(self, event: StreamEvent | dict[str, Any]) -> None:
        content = event["content"]
        if content:
            self.state["full_answer"] += content

    def _render_tool_start(self, event: StreamEvent | dict[str, Any]) -> None:
        """工具调用请求行——与 CLI 一致：``tool_name(args)...`` 单行展示参数摘要。"""
        tool_name = event["tool_name"] or "unknown"
        args_str = _truncate_args(event["tool_args"])
        color = _tool_style(tool_name)
        line = Text()
        line.append(f"{tool_name}", style=color)
        if args_str:
            line.append(f"({args_str})...", style=theme.TEXT_DIM)
        else:
            line.append("...", style=theme.TEXT_DIM)
        self.write(line)

    def _render_skill_active(self, event: StreamEvent | dict[str, Any]) -> None:
        skills = event.get("skills") or []
        if not skills:
            return
        label = Text(t("conv.skills"), style=theme.ACCENT_BRAND)
        for skill in skills:
            label.append("\n  " + str(skill), style=theme.TEXT_SECONDARY)
        self.write(label)

    def _render_memory_recall(self, event: StreamEvent | dict[str, Any]) -> None:
        """Render compact colored memory recall indicator and record items for Ctrl+E drawer."""
        memories = event.get("memories") or []
        if not memories:
            return
        self.state["recalled_memories"] = list(memories)
        top = memories[0]
        top_score = float(top.get("score", 0.0) or 0.0)
        preview = str(top.get("content", "")).replace("\n", " ").strip()[:36]
        line = Text()
        line.append("◈ ", style=theme.ACCENT_BRAND)
        line.append(f"{t('conv.memory_recall')} ({len(memories)})", style=f"bold {theme.ACCENT_BRAND}")
        line.append(f" · top {top_score:.2f}", style=theme.ACCENT_SUCCESS)
        if preview:
            line.append(f" · {preview}", style=theme.TEXT_SECONDARY)
        line.append("  (Ctrl+E)", style=theme.TEXT_DIM)
        self.write(line)

    def _render_tool_end(self, event: StreamEvent | dict[str, Any]) -> None:
        """工具结果行——与 CLI 一致：``✓ tool_name → result_summary``。

        结果全文仍存入 state["tool_results"] 供 Ctrl+E 抽屉查看；此处仅展示 80 字摘要，
        让用户实时看到工具是否成功、大致返回了什么，而不是完全静默。
        """
        tool_name = event["tool_name"] or "unknown"
        summary = _result_summary(event["tool_result"])
        color = _tool_style(tool_name)
        line = Text()
        line.append("  ✓ ", style=theme.ACCENT_SUCCESS)
        line.append(tool_name, style=color)
        line.append(f" → {summary}", style=theme.TEXT_DIM)
        self.write(line)
        if event["tool_result"]:
            self.state["tool_results"].append({"tool": tool_name, "result": event["tool_result"]})

    def _render_done(self) -> None:
        full = self.state["full_answer"].strip()
        if full:
            from engram.backend.app.schemas.stream_events import _strip_skills_leak
            full = _strip_skills_leak(full)
        if full:
            self.write("")
            self.write(Markdown(full, style=theme.TEXT_PRIMARY))
        # 耗时尾行——◈ Build · model · Ns
        round_t0 = self.state.get("round_t0")
        model = self.state.get("model")
        if round_t0 is not None and model:
            import time
            elapsed = time.monotonic() - round_t0
            tail = Text()
            tail.append("  ◈ ", style=theme.ACCENT_BRAND)
            tail.append(t("conv.build"), style=theme.TEXT_PRIMARY)
            tail.append(f" · {model} · {elapsed:.1f}s", style=theme.TEXT_DIM)
            self.write(tail)
        self.write("")
        self.state["full_answer"] = ""
        self.state["_round_active"] = False
        self.state["round_t0"] = None

    def _render_error(self, event: StreamEvent | dict[str, Any]) -> None:
        self.write(Text(f"✗ {event['content']}", style=theme.ACCENT_ERROR))

    def _render_subagent_start(self, event: StreamEvent | dict[str, Any]) -> None:
        """Render compact left-bar notice when a subagent or Pi specialist is dispatched."""
        sid = str(event.get("subagent_id") or "sub")
        is_pi = (event.get("specialist") == "pi") or sid.startswith("pi-")
        parent_sid = str(event.get("parent_subagent_id") or "").strip()
        badge = f"{parent_sid} → {sid}" if parent_sid else sid
        goal = str(event.get("goal") or "").strip()
        preview = f"{goal[:87]}…" if len(goal) > 90 else goal
        start_label = t("conv.pi_start") if is_pi else t("conv.subagent_start")
        accent = theme.ACCENT_WARN if is_pi else theme.ACCENT_BRAND
        line = Text()
        line.append("┃ ", style=accent)
        line.append(f"{start_label} [{badge}]", style=f"bold {accent}")
        if preview:
            line.append(f" · {preview}", style=theme.TEXT_SECONDARY)
        self.write(line)

    def _render_subagent_end(self, event: StreamEvent | dict[str, Any]) -> None:
        """Render compact subagent/Pi completion line and store full output for Ctrl+E drawer."""
        sid = str(event.get("subagent_id") or "sub")
        is_pi = (event.get("specialist") == "pi") or sid.startswith("pi-")
        parent_sid = str(event.get("parent_subagent_id") or "").strip()
        badge = f"{parent_sid} → {sid}" if parent_sid else sid
        status = str(event.get("status") or "completed").lower()
        try:
            duration = float(event.get("duration_seconds") or 0.0)
        except (TypeError, ValueError):
            duration = 0.0
        full_content = str(event.get("content") or event.get("tool_result") or "").strip()
        compact = " ".join(full_content.split())
        preview = f"{compact[:117]}…" if len(compact) > 120 else compact

        if status == "completed":
            mark, style = "✓", theme.ACCENT_SUCCESS
            label = t("conv.pi_done") if is_pi else t("conv.subagent_done")
        elif status == "cancelled":
            mark, style = "■", theme.ACCENT_WARN
            label = t("conv.pi_cancelled") if is_pi else t("conv.subagent_cancelled")
        else:
            mark, style = "✗", theme.ACCENT_ERROR
            label = t("conv.pi_failed") if is_pi else t("conv.subagent_failed")

        line = Text()
        line.append("┃ ", style=style)
        line.append(f"{mark} {label} [{badge}] · {duration:.1f}s", style=style)
        if preview:
            line.append(f" — {preview}", style=theme.TEXT_DIM)
        self.write(line)
        if full_content:
            tool_key = f"pi:{sid}" if is_pi else f"subagent:{sid}"
            self.state["tool_results"].append({"tool": tool_key, "result": full_content})

    def get_selection(self, selection: Selection) -> tuple[str, str] | None:
        """Extract selected text from rendered Strip lines (CJK cell-width safe)."""
        extracted: list[str] = []
        for y in range(len(self.lines)):
            span = selection.get_span(y)
            if span is None:
                continue
            start_x, end_x = span
            strip = self.lines[y]
            cell_len = strip.cell_length
            seg_start = max(0, min(cell_len, start_x))
            seg_end = cell_len if end_x == -1 else max(0, min(cell_len, end_x))
            if seg_end <= seg_start:
                piece = ""
            else:
                piece = strip.crop(seg_start, seg_end).text
                if end_x == -1:
                    piece = piece.rstrip()
            extracted.append(piece)

        text = "\n".join(extracted).rstrip("\n")
        return (text, "\n") if text else None

    def _event_content_offset(self, event: events.MouseEvent) -> Offset:
        """Map widget-relative mouse coordinates to RichLog content (cell_x, line_y)."""
        gx = event.x - self.gutter.left
        gy = event.y - self.gutter.top
        scroll_x, scroll_y = self.scroll_offset
        max_y = max(0, len(self.lines) - 1)
        cy = max(0, min(max_y, gy + int(scroll_y)))
        line_width = self.lines[cy].cell_length if self.lines and cy < len(self.lines) else 0
        cx = max(0, min(line_width, gx + int(scroll_x)))
        return Offset(cx, cy)

    def _set_drag_selection(self, start_off: Offset, cur_off: Offset) -> None:
        """Apply inclusive drag selection across ConversationLog content offsets."""
        sel = Selection.from_offsets(start_off, cur_off)
        end = sel.end if sel.end is not None else cur_off
        end_width = (
            self.lines[end.y].cell_length
            if self.lines and end.y < len(self.lines)
            else 0
        )
        end_x = min(end_width, end.x + 1)
        final_sel = Selection(sel.start, Offset(end_x, end.y))
        try:
            self.screen.selections = {self: final_sel}
        except Exception:
            pass

    def on_mouse_down(self, event: events.MouseDown) -> None:
        if event.button == 1:
            self._drag_start = self._event_content_offset(event)
            self._dragging = True
            self.capture_mouse()
            if hasattr(self.app, "_last_copied_selection"):
                setattr(self.app, "_last_copied_selection", "")
            try:
                self.screen.clear_selection()
            except Exception:
                pass
            event.stop()

    def on_mouse_move(self, event: events.MouseMove) -> None:
        if self._dragging and self._drag_start is not None:
            cur = self._event_content_offset(event)
            if cur != self._drag_start:
                self._set_drag_selection(self._drag_start, cur)
            event.stop()

    def on_mouse_up(self, event: events.MouseUp) -> None:
        if not self._dragging:
            return
        self._dragging = False
        try:
            self.release_mouse()
        except Exception:
            pass
        cur = self._event_content_offset(event)
        start = self._drag_start
        self._drag_start = None
        if start is None or cur == start:
            try:
                self.screen.clear_selection()
            except Exception:
                pass
        else:
            self._set_drag_selection(start, cur)
            copy_cb = getattr(self.app, "_copy_active_selection", None)
            if callable(copy_cb):
                self.call_after_refresh(copy_cb)
        event.stop()

    def render_line(self, y: int) -> Strip:
        """Render a line with safety-orange selection highlight when selected."""
        strip = super().render_line(y)
        selection = self.text_selection
        if selection is not None:
            scroll_x, scroll_y = self.scroll_offset
            span = selection.get_span(scroll_y + y)
            if span is not None:
                start_x, end_x = span
                width = strip.cell_length
                rel_start = max(0, min(width, start_x - scroll_x))
                rel_end = width if end_x == -1 else max(0, min(width, end_x - scroll_x))
                if rel_end > rel_start:
                    parts: list[Strip] = []
                    if rel_start > 0:
                        parts.append(strip.crop(0, rel_start))
                    mid = strip.crop(rel_start, rel_end)
                    highlight = Style(bgcolor=theme.ACCENT_BRAND, color=theme.BG, bold=True)
                    parts.append(
                        Strip(
                            Segment.apply_style(mid, post_style=highlight),
                            mid.cell_length,
                        )
                    )
                    if rel_end < width:
                        parts.append(strip.crop(rel_end, width))
                    return Strip.join(parts)
        return strip
