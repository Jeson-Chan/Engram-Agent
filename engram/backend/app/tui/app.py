"""EngramTUI — 全屏 TUI 应用（textual）。

双状态布局：
- **欢迎态**（``welcome-mode``）：logo 居中 + 副标题 + 居中输入框 + 一行提示。
- **对话态**（``conversation-mode``）：左侧对话列（滚动区 + 底部深灰蒙版输入 box + 细状态行），
  终端足够宽时右侧显示可交互会话信息面板（Context/Compact/MCP/版本）。

首次提交输入时从欢迎态切换到对话态。``engram`` 启动此 TUI；``engram cli`` 回退旧 CLI。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from rich.text import Text

from textual import work
from textual.app import App, ComposeResult
from textual.containers import Container, Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Static, TextArea
from textual.binding import Binding
from textual.message import Message
from textual import events

from engram.backend.app.cli.banner import render_logo
from engram.backend.app.cli.commands import get_registry, handle_command
from engram.backend.app.tui.completion_host import CompletionHost
from engram.backend.app.tui.suggestion_popup import SuggestionPopup
from engram.backend.app.services.stream_service import EngramStreamClient
from engram.backend.app.tui import theme
from engram.backend.app.tui.cockpit import (
    GatewayClient,
    InspectorPanel,
    MemoryPanel,
    RunTimelinePanel,
    SessionSwitcher,
)
from engram.backend.app.tui.guide_screen import GuideScreen
from engram.backend.app.tui.conversation import ConversationLog
from engram.backend.app.tui.help_screen import HelpRequestScreen
from engram.backend.app.tui.mcp_panel import McpPanel
from engram.backend.app.tui.side_panel import SidePanel
from engram.backend.app.tui.status_bar import StatusBar

# 宽屏阈值：>= 此列数时展开右侧会话信息面板（仅全屏/极宽终端触发）。
_WIDE_THRESHOLD = 160


@dataclass
class DraftState:
    """未提交的用户草稿；展示层不得修改 ``text``。"""

    text: str = ""
    visible_line_limit: int = 10
    character_limit: int = 800

    @property
    def line_count(self) -> int:
        return max(len(self.text.splitlines()), 1)

    @property
    def character_count(self) -> int:
        return len(self.text)

    @property
    def is_summarized(self) -> bool:
        return (
            self.line_count > self.visible_line_limit
            or self.character_count > self.character_limit
        )


# ---- Widgets ----


class WelcomeView(Container):
    """欢迎页——logo 居中 + 副标题 + 居中输入框 + 一行提示。

    ``#logo``/``#subtitle``/``#tip`` 用 ``width: 100%`` + ``content-align``/
    ``text-align: center`` 居中——它们是纯文本展示，占满整行再居中文字最稳妥。

    ``#welcome-input`` 不能直接放在 WelcomeView 下用父级 ``align: center middle``
    居中：Textual 的 vertical 布局 align 是把"整组子控件"作为一个块居中（块宽度
    取全部子控件里最宽的那个），块内每个子控件仍然是左对齐拼接，不是逐个居中。
    一旦同一层出现 width:100% 的兄弟（logo/subtitle/tip），或子控件宽度互不相同，
    这个块宽度就会被撑到跟父容器一样宽，居中 offset 直接变 0——表现为除最宽的
    那个子控件外，其余子控件全部贴左，输入框就是这么跟丢的。用 ``InputRow``
    单独包一层：InputRow 自己 width:100%（填满 WelcomeView 宽度），组内只有
    唯一子控件 Input，align 单子控件时行为正常，真正把 Input 居中。
    """

    DEFAULT_CSS = f"""
    WelcomeView {{
        align: center middle;
        height: 1fr;
        background: {theme.BG};
        padding: 0 4;
    }}
    WelcomeView > #logo {{
        width: 100%;
        height: auto;
        content-align: center middle;
        margin: 0 0 1 0;
    }}
    WelcomeView > #subtitle {{
        width: 100%;
        text-align: center;
        color: {theme.ACCENT_BRAND};
        margin: 0 0 2 0;
    }}
    WelcomeView > InputRow {{
        width: 100%;
        height: auto;
        min-height: 3;
        align: center middle;
    }}
    WelcomeView > InputRow > #welcome-input {{
        width: 64;
        max-width: 90%;
        height: 3;
        border: tall {theme.BORDER};
        background: {theme.SURFACE};
        color: {theme.TEXT_PRIMARY};
        padding: 0 1;
    }}
    WelcomeView > InputRow > #welcome-input:focus {{
        border: tall {theme.BORDER_FOCUS};
    }}
    WelcomeView > #tip {{
        width: 100%;
        text-align: center;
        color: {theme.TEXT_DIM};
        margin: 1 0 0 0;
    }}
    """


class InputRow(Container):
    """欢迎页输入框的单独居中层——见 ``WelcomeView`` docstring 的对齐说明。"""


class ConversationInput(TextArea):
    """对话页输入框——多行 TextArea，支持粘贴多行内容不丢失。

    替代原生 ``Input``：``Input._on_paste`` 用 ``splitlines()[0]`` 截断多行粘贴，
    导致粘贴文章 / 代码片段只剩第一行，后续行被静默丢弃。TextArea 原生支持多行，
    ``_on_paste`` 完整保留，从根源消除内容丢失。

    交互（保持原 Input UX 同时支持多行编辑）：
    - ``Enter``：发送（与原 Input 一致，避免破坏既有使用习惯）。
    - ``Ctrl+Enter`` / ``Alt+Enter``：插入换行（终端能区分这两个组合键时）。
      覆盖 TextArea 默认的 ``Enter`` 换行行为——默认行为下用户敲 Enter 期望发送，
      而不是换行，必须改。

    高度策略（``_on_text_area_changed``）：按内容行数动态设高，封顶
    ``MAX_VISIBLE_LINES``。不能用 ``height: auto``——TextArea 是 ScrollView
    子类，``auto`` 会让它尝试渲染全部行（无封顶），长粘贴（30+ 行）触发持续
    layout 重算 + 容器级联 resize → 欢迎页 InputRow 错位 / 对话页输入卡死光标失效。
    """

    MAX_VISIBLE_LINES = 10
    """最大可见行数——超过此行数后 TextArea 内部滚动，避免撑高容器。"""

    BINDINGS = [
        # ctrl+c 不在输入框层绑定：复制走终端原生选区（Shift+拖动），
        # Ctrl+C 让给 App 级 quit（与提示条文案一致）。
        Binding("ctrl+z", "undo", "Undo", show=False, priority=True),
        Binding("ctrl+y", "redo", "Redo", show=False, priority=True),
    ]

    class Submitted(Message):
        """提交事件——对应原 ``Input.Submitted``，保持 App 层 handler 签名兼容。"""

        def __init__(self, input: "ConversationInput", value: str) -> None:
            self.input = input
            self.value = value
            super().__init__()

    DEFAULT_CSS = f"""
    ConversationInput {{
        height: 1;
        border: none;
        background: transparent;
        color: {theme.TEXT_PRIMARY};
        padding: 0;
    }}
    ConversationInput:focus {{
        border: none;
        background: transparent;
    }}
    """

    def _on_text_area_changed(self, event: TextArea.Changed) -> None:
        """按内容调整高度；欢迎页保留 tall 边框所需的三行最小高度。"""
        try:
            line_count = self.document.line_count
            minimum_height = 3 if self.id == "welcome-input" else 1
            self.styles.height = max(
                minimum_height,
                min(line_count, self.MAX_VISIBLE_LINES),
            )
        except Exception:
            pass

    async def _on_key(self, event: events.Key) -> None:
        # command-completion：补全浮层打开时，↑↓/Tab/Esc 优先由补全逻辑消费
        # （覆盖 TextArea 的光标移动与 tab 缩进默认行为）。
        try:
            if self.app.completion_key(self, event.key):  # type: ignore[attr-defined]
                event.stop()
                event.prevent_default()
                return
        except Exception:
            pass
        # Enter（无修饰键）→ 发送。覆盖 TextArea 默认的 ``enter → 插入 \n``。
        #TextArea 默认在 ``_on_key`` 里把 ``enter`` 映射为 ``\n`` 插入，不走 BINDINGS，
        # 所以光在 BINDINGS 里加 binding 无效，必须在此拦截。
        if event.key == "enter":
            event.stop()
            event.prevent_default()
            self.post_message(self.Submitted(self, self.text))
            return
        # Ctrl+Enter / Alt+Enter → 手动换行。终端能区分这两个组合键时才触发——
        # 大多数现代终端（Windows Terminal / iTerm2 / kitty / alacritty）支持。
        if event.key in ("ctrl+enter", "alt+enter"):
            event.stop()
            event.prevent_default()
            self.insert("\n")
            return
        await super()._on_key(event)


class DraftSummary(Static):
    """长草稿折叠展示；完整文本由 ``DraftState`` 保存。"""

    can_focus = True
    BINDINGS = [
        Binding("enter", "submit_draft", "Send", show=False),
        Binding("ctrl+e", "edit_draft", "Edit", show=False),
        Binding("escape", "clear_draft", "Clear", show=False),
    ]

    DEFAULT_CSS = f"""
    DraftSummary {{
        height: auto;
        background: {theme.SURFACE};
        border-left: solid {theme.ACCENT_USER};
        padding: 1 2;
        color: {theme.TEXT_PRIMARY};
    }}
    DraftSummary:focus {{
        border-left: solid {theme.BORDER_FOCUS};
    }}
    """

    def __init__(self, draft: DraftState, *, id: str) -> None:
        super().__init__(self._format_draft(draft), id=id)
        self.draft = draft

    @staticmethod
    def _format_draft(draft: DraftState) -> str:
        preview = next((line.strip() for line in draft.text.splitlines() if line.strip()), "")
        if len(preview) > 72:
            preview = f"{preview[:72]}…"
        return (
            f"[Pasted · {draft.line_count} lines · {draft.character_count} chars]\n"
            f"{preview}\n"
            "Enter send full draft  ·  Ctrl+E edit  ·  Esc clear"
        )

    def action_submit_draft(self) -> None:
        self.post_message(ConversationInput.Submitted(self, self.draft.text))

    def action_edit_draft(self) -> None:
        self.app.open_draft_editor()

    def action_clear_draft(self) -> None:
        self.app.clear_draft()

    def refresh_draft(self, draft: DraftState) -> None:
        self.draft = draft
        self.update(self._format_draft(draft))


class DraftEditor(ModalScreen[str | None]):
    """长草稿完整编辑视图。"""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
        Binding("ctrl+enter", "submit_draft", "Send", show=False),
    ]

    DEFAULT_CSS = f"""
    DraftEditor {{ align: center middle; background: $background 0%; }}
    DraftEditor > #draft-editor-box {{
        width: 90%; height: 80%; background: {theme.SURFACE};
        border: solid {theme.BORDER_FOCUS}; padding: 1 2;
    }}
    DraftEditor #draft-editor-input {{ height: 1fr; border: none; }}
    DraftEditor #draft-editor-actions {{ height: 3; align: right middle; }}
    """

    def __init__(self, text: str) -> None:
        super().__init__()
        self._text = text

    def compose(self) -> ComposeResult:
        with Container(id="draft-editor-box"):
            yield Static("Edit full draft · Ctrl+Enter send · Esc keep editing later")
            yield TextArea(self._text, soft_wrap=True, id="draft-editor-input")
            with Horizontal(id="draft-editor-actions"):
                yield Button("Keep draft", id="draft-cancel")
                yield Button("Send", variant="primary", id="draft-send")

    def on_mount(self) -> None:
        self.query_one("#draft-editor-input", TextArea).focus()

    def action_cancel(self) -> None:
        self.dismiss(self.query_one("#draft-editor-input", TextArea).text)

    def action_submit_draft(self) -> None:
        self.dismiss(self.query_one("#draft-editor-input", TextArea).text)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "draft-send":
            self.action_submit_draft()
        elif event.button.id == "draft-cancel":
            self.action_cancel()


class InputBox(Container):
    """底部深灰输入框——直角矩形 + 左细竖线，和历史消息卡片同一视觉语言，简约极客。

    内含输入行 + Build·模型 信息行，统一间距。上下留白全部用 InputBox 自身的
    padding 控制（不再额外给子控件加 margin），避免两套间距机制在窗口重绘/
    resize 时相互打架造成错位。
    """

    DEFAULT_CSS = f"""
    InputBox {{
        height: auto;
        background: {theme.SURFACE};
        border-left: solid {theme.ACCENT_USER};
        padding: 1 2 1 2;
        margin: 0 2 0 2;
    }}
    InputBox:focus-within {{
        border-left: solid {theme.BORDER_FOCUS};
    }}
    InputBox > #input-info {{
        height: 1;
        color: {theme.TEXT_SECONDARY};
        padding: 0;
        margin: 0;
    }}
    """


# ---- App ----


class EngramTUI(CompletionHost, App):
    """Engram 全屏 TUI——双状态布局（CompletionHost 提供斜杠命令补全）。"""

    # Textual 内置 ctrl+p command palette 已无自定义对应面板（占位面板已删，
    # 命令发现唯一入口 /help）；保持关闭，Ctrl+P 无响应。
    ENABLE_COMMAND_PALETTE = False

    CSS = f"""
    Screen {{
        background: {theme.BG};
    }}

    /* 欢迎态：仅显示 WelcomeView */
    EngramTUI.welcome-mode WelcomeView {{ display: block; }}
    EngramTUI.welcome-mode #conv-body {{ display: none; }}

    /* 欢迎页补全浮层：与 #welcome-input 同宽（64）随 InputRow 居中。
    必须放 App 级 CSS——Textual 8 把 widget DEFAULT_CSS 作用域限定到
    本 widget 类，裸 #id 选择器匹配不到自身，规则会静默失效
    （曾导致浮层撑满整行、把居中输入框顶到左边）。 */
    #welcome-completion {{
        width: 64;
        max-width: 90%;
    }}

    /* 对话态：显示对话主体 */
    EngramTUI.conversation-mode WelcomeView {{ display: none; }}
    EngramTUI.conversation-mode #conv-body {{ display: block; }}
    EngramTUI.welcome-mode #welcome-summary {{ display: none; }}
    EngramTUI.welcome-mode.draft-summary #welcome-input {{ display: none; }}
    EngramTUI.welcome-mode.draft-summary #welcome-summary {{ display: block; }}
    EngramTUI.conversation-mode #conv-summary {{ display: none; }}
    EngramTUI.conversation-mode.draft-summary #conv-input {{ display: none; }}
    EngramTUI.conversation-mode.draft-summary #conv-summary {{ display: block; }}

    #conv-body {{
        layout: horizontal;
        height: 1fr;
        padding: 0 0 1 0;
    }}
    #main-col {{
        width: 1fr;
        height: 1fr;
    }}
    #side {{
        width: 44;
        display: none;
    }}
    /* 宽屏才展开右侧会话信息面板 */
    EngramTUI.wide.conversation-mode #side {{ display: block; }}

    #exec-panel {{
        height: 1;
        color: {theme.TEXT_SECONDARY};
        background: {theme.SURFACE};
        padding: 0 2;
        margin: 0 2;
        display: none;
    }}
    EngramTUI.conversation-mode.running #exec-panel {{ display: block; }}
    """

    BINDINGS = [
        Binding("ctrl+c", "quit", "Quit", show=False),
        Binding("ctrl+l", "clear_screen", "Clear", show=False),
        Binding("escape", "cancel_run", "Cancel", show=False, priority=True),
        Binding("ctrl+n", "toggle_mcp_panel", "MCP", show=True, priority=True),
        Binding("ctrl+b", "toggle_settings", "Settings", show=True, priority=True),
        # 研究驾驶舱（tui-research-cockpit 任务 6.1/6.2/6.3）。
        # 键位（review medium）：避开 Ctrl+M/Ctrl+J——多数终端把它们透传为
        # CR/LF（Textual 报成 enter），会变成"按 Memory 键发送消息"。
        Binding("ctrl+k", "session_switcher", "Sessions", show=True, priority=True),
        Binding("ctrl+o", "run_timeline", "Run", show=True, priority=True),
        Binding("ctrl+g", "memory_panel", "Memory", show=True, priority=True),
        Binding("ctrl+u", "inspector", "Inspector", show=True, priority=True),
    ]

    def __init__(self, runtime: Any, provider: str | None = None, model: str | None = None) -> None:
        super().__init__()
        self.runtime = runtime
        self.provider = provider
        self.model = model
        self._first_input = True
        self._startup_warnings_flushed = False
        self.draft = DraftState()
        # 驾驶舱状态：当前活跃 thread（可切换）+ 网关客户端（只读面板数据源）
        self.active_thread_id = runtime.thread_id
        self.active_thread_title = "会话 1"
        self._thread_count = 1
        self._gateway = GatewayClient()
        self._gateway_session_id: str | None = None
        self._active_thread_dir = None  # 切换会话时重派生（review medium）
        self.cli_state: dict[str, Any] = {
            "pending_expert_mode": None,
            "pending_report": None,
            "pending_mcp_reload": None,
            "mode": "expert" if runtime.config.runtime.expert_mode else "default",
            "model": self._resolve_model_name(),
            "provider": provider or "",
            "current_tokens": 0,
            "current_fraction": 0.0,
            "current_window": self._resolve_window(),
            "mcp_count": 0,
            "msg_count": 0,
            "sandbox_id": "",
            "mcp_servers": [],
            "_running": False,
        }
        self.registry = get_registry()

    def _resolve_model_name(self) -> str:
        """Build 信息行展示的模型名——取当前活跃 provider 的真实 model 名
        （如 deepseek-v4-flash），不是 provider 链名（如 openai,qwen,deepseek）。
        与 _resolve_window 用同一模型对象来源，保证两处展示互相一致。
        """
        try:
            model = self.runtime.capability_registry.get_model("researcher")
            from engram.backend.agents.context_engineering.utilities import resolve_model_name
            name = resolve_model_name(model)
            if name:
                return name
        except Exception:
            pass
        try:
            from engram.backend.agents.leader.agent import _resolve_actual_model_name
            return _resolve_actual_model_name(self.runtime.capability_registry)
        except Exception:
            return "?"

    def _resolve_window(self) -> int:
        """上下文容量：与治理策略同一来源——registry.get_model("researcher") →
        resolve_window_size 穿透 FallbackChatModel 取活跃 provider 真实窗口。
        首个 budget 事件回流后会用 governance 的 window 覆盖此初始值。"""
        try:
            model = self.runtime.capability_registry.get_model("researcher")
            from engram.backend.agents.context_engineering.utilities import resolve_window_size
            w = resolve_window_size(model)
            if w > 0:
                return w
        except Exception:
            pass
        return 128000

    def _resolve_mcp_count(self) -> int:
        try:
            from engram.backend.agents.agent_tools.mcp_metadata import count_mcp_tools

            return count_mcp_tools(self.runtime)
        except Exception:
            return 0

    def _input_info(self) -> str:
        model = self.cli_state["model"]
        provider = self.cli_state.get("provider") or ""
        base = f"■ Build · {model}"
        return f"{base}  {provider}" if provider else base

    # ---- 补全宿主数据源（command-completion；候选/按键逻辑在 CompletionHost mixin）----

    def _skill_names(self) -> list[str]:
        mgr = getattr(self.runtime, "skill_manager", None)
        if mgr is None:
            return []
        try:
            return [s["name"] for s in mgr.list_skills()]
        except Exception:
            return []

    def _provider_names(self) -> list[str]:
        try:
            from engram.backend.agents.config.provider_config import (
                discover_available_providers,
            )

            return [p.provider for p in discover_available_providers()]
        except Exception:
            return []

    def compose(self) -> ComposeResult:
        # 欢迎页（居中 logo + 副标题 + 输入框 + 提示）
        subtitle = f"v1.0.0 · {self.cli_state['mode']} · {self.cli_state['model']}"
        yield WelcomeView(
            Static(render_logo(), id="logo"),
            Static(subtitle, id="subtitle"),
            InputRow(
                SuggestionPopup(id="welcome-completion"),
                ConversationInput(placeholder="Ask anything...  (输入 / 查看命令)", id="welcome-input"),
                DraftSummary(self.draft, id="welcome-summary"),
            ),
            Static("", id="tip"),
        )
        # 对话主体：左对话列 + 右信息面板
        yield Horizontal(
            Vertical(
                ConversationLog(),
                Static("", id="exec-panel"),
                InputBox(
                    SuggestionPopup(id="conv-completion"),
                    ConversationInput(
                        placeholder="Ask anything...  (输入 / 查看命令 · Enter 发送 · Ctrl+Enter 换行)",
                        id="conv-input",
                    ),
                    DraftSummary(self.draft, id="conv-summary"),
                    Static("", id="input-info"),
                ),
                StatusBar(),
                id="main-col",
            ),
            SidePanel(id="side"),
            id="conv-body",
        )

    def on_mount(self) -> None:
        self._apply_markdown_theme()
        self.add_class("welcome-mode")
        self._apply_responsive(self.size.width)
        self._emit_startup_warnings()
        self._load_mcp_count()
        self.query_one("#welcome-input", ConversationInput).focus()

    def _emit_startup_warnings(self) -> None:
        warnings = list(getattr(self.runtime, "startup_warnings", ()) or ())
        if not warnings:
            return
        try:
            self.notify("\n".join(f"⚠ {w}" for w in warnings), severity="warning", timeout=8)
        except Exception:
            pass

    def _flush_startup_warnings_to_conv(self) -> None:
        if self._startup_warnings_flushed:
            return
        warnings = list(getattr(self.runtime, "startup_warnings", ()) or ())
        if not warnings:
            self._startup_warnings_flushed = True
            return
        try:
            conv = self.query_one(ConversationLog)
            for w in warnings:
                conv.write(Text(f"⚠ {w}", style=theme.ACCENT_WARN))
            self._startup_warnings_flushed = True
        except Exception:
            pass

    def _apply_markdown_theme(self) -> None:
        """agent 输出的 Markdown 标题统一改成深橙→橙色（呼应参考设计的标题色），
        不用 Rich Markdown 默认的紫色系。``self.console`` 是 RichLog.write() 实际
        用来渲染的 Console（见 textual RichLog.write 内部用 ``self.app.console``），
        push_theme 覆盖 ``markdown.h1``~``h6`` 的 style 即可全局生效，不用逐处传参。
        """
        from rich.theme import Theme
        heading_style = f"bold {theme.ACCENT_THOUGHT}"
        self.console.push_theme(Theme({
            "markdown.h1": heading_style,
            "markdown.h2": heading_style,
            "markdown.h3": heading_style,
            "markdown.h4": heading_style,
            "markdown.h5": heading_style,
            "markdown.h6": theme.ACCENT_THOUGHT,
        }))

    def on_resize(self, event: Any) -> None:
        self._apply_responsive(event.size.width)

    def _apply_responsive(self, width: int) -> None:
        if width >= _WIDE_THRESHOLD:
            self.add_class("wide")
            self._refresh_side_panel()
        else:
            self.remove_class("wide")

    def _refresh_side_panel(self) -> None:
        try:
            self.query_one(SidePanel).update_state(self.cli_state)
        except Exception:
            pass

    def action_cancel_run(self) -> None:
        """Esc: single press = interrupt (resumable), double within 3s = rollback."""
        # App 级 escape 是 priority 绑定：弹层自己的 priority escape 会被它抢先，
        # 导致 Ctrl+P/K/G/U/O/N/B 面板按 Esc 关不掉。有弹层时优先关弹层。
        if isinstance(self.screen, ModalScreen):
            self.screen.dismiss(None)
            return
        # SettingsScreen 等普通 Screen 用 push_screen 叠在 base 之上——
        # 同样要能被 Esc 关闭，否则后续按键都会被它吞掉。
        if len(getattr(self, "screen_stack", [])) > 1:
            self.pop_screen()
            return
        # command-completion：Esc 关闭补全浮层优先于取消运行（priority 绑定抢先于输入框）
        for selector in self.COMPLETION_POPUPS.values():
            try:
                popup = self.query_one(selector, SuggestionPopup)
            except Exception:
                continue
            if popup.visible:
                popup.hide()
                return
        worker = getattr(self, "_research_worker", None)
        if not self.cli_state.get("_running") and not (worker is not None and worker.is_running):
            return
        now = time.monotonic()
        last_esc = getattr(self, "_last_esc_time", 0)
        if now - last_esc < 3.0:
            self._cancel_run(action="rollback")
            self._last_esc_time = 0
        else:
            self._cancel_run(action="interrupt")
            self._last_esc_time = now

    def _cancel_run(self, action: str = "interrupt") -> None:
        """Cancel current run: stop stream + journal + UI cleanup."""
        from rich.text import Text
        conv = self.query_one(ConversationLog)
        label = "interrupted" if action == "interrupt" else "abandoned"
        conv.write(Text(f"⏹ Run {label} by user.", style=theme.ACCENT_WARN))
        # 真正取消后台 worker（旧实现只改 UI 状态，graph/LLM 请求仍在跑：
        # ESC 后旧 run 继续占着模型连接，新请求排队 → “模型不回应”）。
        worker = getattr(self, "_research_worker", None)
        if worker is not None and worker.is_running:
            worker.cancel()
        self.cli_state["_running"] = False
        self.remove_class("running")
        self.query_one(StatusBar).update_state(self.cli_state)
        self._update_exec_panel(None)
        self._focus_conv_input()

    def _sync_mcp_ui_state(self) -> None:
        """同步更新 cli_state 的 MCP 工具数与 server 列表、欢迎页提示与侧边栏。"""
        count = self._resolve_mcp_count()
        self.cli_state["mcp_count"] = count
        mcp_mgr = getattr(self.runtime, "mcp_manager", None) if self.runtime else None
        self.cli_state["mcp_servers"] = mcp_mgr.list_servers() if mcp_mgr else []
        try:
            self._apply_mcp_count(count)
        except Exception:
            self._refresh_side_panel()

    @work(thread=True)
    def _load_mcp_count(self) -> None:
        count = self._resolve_mcp_count()
        self.cli_state["mcp_count"] = count
        mcp_mgr = getattr(self.runtime, "mcp_manager", None) if self.runtime else None
        self.cli_state["mcp_servers"] = mcp_mgr.list_servers() if mcp_mgr else []
        self.call_from_thread(self._apply_mcp_count, count)

    def _apply_mcp_count(self, count: int) -> None:
        tip = self.query_one("#tip", Static)
        mcp_hint = f"{count} MCP tools" if count else "no MCP tools"
        warnings = list(getattr(self.runtime, "startup_warnings", ()) or ())
        warn_hint = f"  ·  ⚠ {len(warnings)} startup warning(s)" if warnings else ""
        tip.update(f"{mcp_hint}{warn_hint}  ·  Shift+拖动选取复制  ·  /help 命令  ·  Ctrl+C 退出")
        self._refresh_side_panel()

    def action_clear_screen(self) -> None:
        if self.has_class("conversation-mode"):
            self.query_one(ConversationLog).clear()

    def action_toggle_mcp_panel(self) -> None:
        """Ctrl+N 弹出/收起 MCP 管理面板（运行时加载 MCP server）。"""
        if isinstance(self.screen, McpPanel):
            self.pop_screen()
        else:
            mcp_manager = getattr(self.runtime, "mcp_manager", None) if self.runtime else None
            self.push_screen(McpPanel(mcp_manager, self.runtime), self._on_mcp_panel_closed)

    def _on_mcp_panel_closed(self, _result: Any = None) -> None:
        self._sync_mcp_ui_state()

    # ---- 研究驾驶舱（tui-research-cockpit） ----

    def _register_gateway_session(self, thread_id: str | None = None, title: str | None = None) -> None:
        """把当前会话注册进网关注册表（fix-tui-smoke-issues，方案 A）。

        幂等（同 thread_id 网关侧返回既有记录）；网关离线静默跳过——
        注册失败不影响对话主链路。注册后 Ctrl+K 列表、运行时间线、
        记忆面板的数据源一致（gateway.db）。
        """
        tid = thread_id or self.active_thread_id
        if not tid or self._gateway_session_id:
            return  # 无 thread 或已注册本会话
        try:
            record = self._gateway.create_session(
                tid, title or self.active_thread_title,
            )
        except Exception:
            record = None
        if record and record.get("thread_id") == tid:
            self._gateway_session_id = record.get("session_id")

    def action_session_switcher(self) -> None:
        """Ctrl+K：会话切换器（网关会话列表 + 新建 + 离线回退）。"""
        if isinstance(self.screen, SessionSwitcher):
            self.pop_screen()
        else:
            user_id = "default-user"
            self.push_screen(
                SessionSwitcher(
                    self._gateway, user_id,
                    active_session_id=self._gateway_session_id,
                    fallback_threads=self._checkpoint_thread_ids(),
                ),
                self._on_session_picked,
            )

    def _checkpoint_thread_ids(self) -> list[str]:
        """checkpointer 里的 distinct thread_id（最近优先，上限 30）。

        网关离线时切换器的回退数据源（fix-tui-smoke-issues 方案 A）；
        checkpointer 缺失/异常静默返空——回退列表只是增强，不能挡住面板。
        """
        try:
            graph = getattr(self.runtime.leader_agent, "graph", None)
            checkpointer = getattr(graph, "checkpointer", None)
            if checkpointer is None:
                return []
            from engram.backend.app.tui.checkpoint_threads import list_thread_ids

            return list_thread_ids(checkpointer, limit=30)
        except Exception:
            return []

    def _on_session_picked(self, result: str | None) -> None:
        if result is None:
            return
        # 切换前先退出欢迎态（review medium：welcome-mode 下 conv-body 隐藏，
        # 否则 banner/历史回放写进不可见 log）
        self._enter_conversation_mode()
        if result == "__new__":
            from engram.backend.app.bootstrap import _make_thread_id

            self._thread_count += 1
            self.active_thread_id = _make_thread_id()
            self.active_thread_title = f"会话 {self._thread_count}"
            self._gateway_session_id = None
            self._active_thread_dir = None
            # 注册进网关注册表（方案 A）：切换器/时间线/记忆面板数据源一致
            self._register_gateway_session()
            conv = self.query_one(ConversationLog)
            conv.clear()
            conv.write(Text(
                f"◈ 新会话已创建（thread {self.active_thread_id}）——从空对话开始",
                style=theme.ACCENT_BRAND,
            ))
            self._focus_conv_input()
            return
        # 切到网关已有会话：SessionSwitcher 直接 dismiss 记录（不再二次拉
        # HTTP 列表——review medium：阻塞 + 无匹配时静默丢弃选择）
        record = result if isinstance(result, dict) else None
        if record is None:
            return
        self.active_thread_id = record["thread_id"]
        self.active_thread_title = str(
            (record.get("metadata") or {}).get("title") or f"会话 {record['session_id'][:8]}",
        )
        self._gateway_session_id = record["session_id"]
        self._active_thread_dir = None
        self._load_thread_history()

    def _enter_conversation_mode(self) -> None:
        """确保对话态（首次输入前的 Ctrl+K 切换也需要）。"""
        if self._first_input:
            self._first_input = False
            self.remove_class("welcome-mode")
            self.remove_class("draft-summary")
            self.add_class("conversation-mode")
            self.query_one("#input-info", Static).update(self._input_info())
            self.query_one(StatusBar).update_state(self.cli_state)
            self._refresh_side_panel()
            self.call_after_refresh(self._flush_startup_warnings_to_conv)
            self.call_after_refresh(self._focus_conv_input)

    @work(exclusive=True, group="history")
    async def _load_thread_history(self) -> None:
        """复用 thread 加载历史：graph.aget_state(active_thread) → 对话区回放。

        review high：必须在 worker 里 await（Textual 回调在事件循环内，
        旧 asyncio.run 必抛 RuntimeError → except 吞成误导性"历史不可读"）。
        """
        conv = self.query_one(ConversationLog)
        conv.clear()
        conv.write(Text(
            f"◈ 会话「{self.active_thread_title}」（thread {self.active_thread_id}）",
            style=theme.ACCENT_BRAND,
        ))
        try:
            graph = self.runtime.leader_agent.graph
            snapshot = await graph.aget_state(
                {"configurable": {"thread_id": self.active_thread_id}},
            )
            values = getattr(snapshot, "values", None) or {}
            messages = values.get("messages", []) if isinstance(values, dict) else []
            conv.render_history(messages)
            if not messages:
                conv.write(Text("（空会话）", style="dim"))
        except Exception as exc:
            conv.write(Text(f"历史不可读（{type(exc).__name__}）——继续新对话即可", style="dim"))
        self._focus_conv_input()

    def action_run_timeline(self) -> None:
        """Ctrl+R：Run 时间线（网关只读 API）。"""
        if isinstance(self.screen, RunTimelinePanel):
            self.pop_screen()
        else:
            self.push_screen(RunTimelinePanel(
                self._gateway, self._gateway_session_id,
                thread_id=self.active_thread_id,
            ))

    def action_memory_panel(self) -> None:
        """Ctrl+M：Memory 面板（网关只读 API）。"""
        if isinstance(self.screen, MemoryPanel):
            self.pop_screen()
        else:
            self.push_screen(MemoryPanel(self._gateway, "default-user"))

    def action_inspector(self) -> None:
        """Ctrl+U：Inspector（模型/模式/能力 + Context 预算）。"""
        if isinstance(self.screen, InspectorPanel):
            self.pop_screen()
        else:
            self.push_screen(InspectorPanel(self._gateway, self.cli_state))

    def action_toggle_settings(self) -> None:
        """Ctrl+B 弹出/收起配置面板（编辑 API Key / Base URL，直写 .env）。"""
        from pathlib import Path
        from engram.backend.app.tui.settings_screen import SettingsScreen

        if isinstance(self.screen, SettingsScreen):
            self.pop_screen()
        else:
            env_path = Path(__file__).parents[4] / ".env"
            if not env_path.exists():
                from rich.text import Text
                conv = self.query_one(ConversationLog)
                conv.write(Text(".env not found — run setup wizard first.", style="dim"))
                return
            self.push_screen(SettingsScreen(env_path))

    def _focus_conv_input(self) -> None:
        """聚焦对话输入框（切换布局/完成一轮后调用，确保可继续输入）。"""
        try:
            if self.has_class("conversation-mode"):
                self.query_one("#conv-input", ConversationInput).focus()
        except Exception:
            pass

    def _render_draft(self) -> None:
        for summary_id in ("#welcome-summary", "#conv-summary"):
            self.query_one(summary_id, DraftSummary).refresh_draft(self.draft)
        if self.draft.is_summarized:
            self.add_class("draft-summary")
            active_summary = "#conv-summary" if self.has_class("conversation-mode") else "#welcome-summary"
            self.query_one(active_summary, DraftSummary).focus()
        else:
            self.remove_class("draft-summary")

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        if not isinstance(event.text_area, ConversationInput):
            return
        if event.text_area.text == self.draft.text:
            return
        self.draft.text = event.text_area.text
        self._render_draft()

    def clear_draft(self) -> None:
        self.draft.text = ""
        for input_id in ("#welcome-input", "#conv-input"):
            input_widget = self.query_one(input_id, ConversationInput)
            if input_widget.text:
                input_widget.text = ""
        self._render_draft()
        self._focus_conv_input()

    def open_draft_editor(self) -> None:
        self.push_screen(DraftEditor(self.draft.text), self._save_edited_draft)

    def _save_edited_draft(self, text: str | None) -> None:
        if text is None:
            return
        self.draft.text = text
        for input_id in ("#welcome-input", "#conv-input"):
            input_widget = self.query_one(input_id, ConversationInput)
            if input_widget.text != text:
                input_widget.text = text
        self._render_draft()

    async def on_conversation_input_submitted(self, event: ConversationInput.Submitted) -> None:
        text = event.value.strip()
        # command-completion：提交后收起浮层
        try:
            popup = self._completion_popup(event.input)
            if popup is not None:
                popup.hide()
        except Exception:
            pass
        self.clear_draft()
        if not text:
            return

        # Steer: running 时用户输入不中断，排队等当前工具 batch 完成后注入
        if self.cli_state.get("_running") and not text.startswith("/"):
            self._queue_steer(text)
            return

        # 首次输入：从欢迎态切换到对话态
        if self._first_input:
            self._enter_conversation_mode()
            # 注册进网关注册表（方案 A）：欢迎页首条消息产生真实对话的 thread
            self._register_gateway_session()

        # / 命令
        if text.startswith("/"):
            self._handle_command(text)
            return

        # 意图识别
        from engram.backend.agents.intent import default_intent_tree
        intent_tree = default_intent_tree(report_handler=self._handle_report_intent)
        if intent_tree.detect_and_dispatch(text, self.runtime):
            return

        # 研究流：先等上一轮 worker 真正取消，避免两个 graph 并发跑同一 thread
        await self._stop_previous_research()
        self._research_worker = self._run_research(text)

    async def _stop_previous_research(self) -> None:
        """取消并等待上一轮 research worker 完全退出。

        仅 cancel() 不够：旧 worker 可能还在 await 内，两个 graph 并发操作同一
        thread/模型客户端会让新请求排队或互踩。等待退出后再启动新 run。
        """
        worker = getattr(self, "_research_worker", None)
        if worker is None or not worker.is_running:
            return
        worker.cancel()
        try:
            await worker.wait()
        except Exception:
            pass

    def _handle_command(self, cmd: str) -> None:
        """处理 / 命令。"""
        from pathlib import Path
        from rich.console import Console
        from io import StringIO

        buf = StringIO()
        temp_console = Console(file=buf, force_terminal=False, width=100)
        conv = self.query_one(ConversationLog)

        class _MockRenderer:
            state = conv.state
            def expand_last_round(self):
                conv.expand_last_round()
            def _stop_spinner(self):
                pass

        should_exit = handle_command(
            cmd, temp_console, _MockRenderer(), self.cli_state, self.runtime,
        )

        output = buf.getvalue().strip()
        if output:
            from rich.text import Text
            conv.write(Text(output))

        if should_exit:
            self.exit()

        # /guide：打开分步配置向导（commands.py 不依赖 TUI——pending 标记桥接）
        pending_guide = self.cli_state.get("pending_guide")
        if pending_guide is not None:
            self.cli_state["pending_guide"] = None
            self.push_screen(GuideScreen(Path(__file__).resolve().parents[4] / ".env"))

        pending = self.cli_state.get("pending_expert_mode")
        if pending is not None:
            self.runtime = self.runtime.switch_expert_mode(expert_mode=pending)
            self.cli_state["pending_expert_mode"] = None
            self.cli_state["mode"] = "expert" if pending else "default"
            self.cli_state["model"] = self._resolve_model_name()
            self.query_one("#input-info", Static).update(self._input_info())
            self.query_one(StatusBar).update_state(self.cli_state)
            self._refresh_side_panel()

        pending_report = self.cli_state.get("pending_report")
        if pending_report is not None:
            self.cli_state["pending_report"] = None
            self._trigger_report(pending_report)

        if self.cli_state.get("pending_mcp_reload"):
            self.cli_state["pending_mcp_reload"] = None
            try:
                self.runtime = self.runtime.reload_mcp_tools()
                self._sync_mcp_ui_state()
                count = self.cli_state.get("mcp_count", 0)
                from rich.text import Text
                conv.write(Text(f"✓ MCP tools reloaded ({count} MCP tools)", style="green"))
            except Exception as exc:
                from rich.text import Text
                conv.write(Text(f"✗ MCP reload failed: {exc}", style=theme.ACCENT_WARN))

    def _handle_report_intent(self, intent: Any, rt: Any) -> bool:
        self.cli_state["pending_report"] = ""
        return True

    def _trigger_report(self, topic: str) -> None:
        conv = self.query_one(ConversationLog)
        from rich.text import Text
        conv.write(Text(f"Generating report{' on: ' + topic if topic else ''}...", style="cyan"))
        try:
            # surface-parity 修复：AppRuntime 无 generate_report——真实入口是
            # 渠道无关的 generate_report_from_thread（此前 AttributeError 被吞，
            # /report 实际从未生成过报告）。
            from engram.backend.agents.reporting import generate_report_from_thread

            result = generate_report_from_thread(runtime=self.runtime, topic=topic or None)
            where = f" → {result.artifact_path}" if result.artifact_path else ""
            conv.write(Text(f"Report generated{where}", style="green"))
        except Exception as exc:
            conv.write(Text(f"Report failed: {exc}", style="red"))

    @work(exclusive=True, group="research")
    async def _run_research(self, question: str) -> None:
        """流式研究——EngramStreamClient → ConversationLog + StatusBar + SidePanel。"""
        conv = self.query_one(ConversationLog)
        status = self.query_one(StatusBar)

        conv.render_user_input(question)
        conv.state["round_t0"] = time.monotonic()
        conv.state["model"] = self.cli_state["model"]

        self.cli_state["_running"] = True
        status.update_state(self.cli_state)
        self.add_class("running")
        self._run_start_time = time.monotonic()

        try:
            # thread_dir 按活跃 thread 派生（review medium：固定 runtime.thread_dir
            # 会把切换后的 run 日志写进旧 thread 目录，事件/产物解析找不到）
            active_thread_dir = getattr(self, "_active_thread_dir", None)
            if active_thread_dir is None:
                from pathlib import Path as _Path

                active_thread_dir = (
                    _Path(self.runtime.config.runtime.logs_root)
                    / "threads" / self.active_thread_id
                )
                self._active_thread_dir = active_thread_dir
            ctx = self.runtime.run_manager.create_run(
                thread_id=self.active_thread_id,
                user_id="default-user",
                run_id=None,
                model_name=self.runtime.researcher_model_name,
                thread_dir=active_thread_dir,
            )
            self.runtime.run_manager.mark_running(ctx.run_id)
            config = self._build_stream_config(ctx)
            client = EngramStreamClient(graph=self.runtime.leader_agent.graph, config=config)

            async for event in client.stream(question):
                budget = event.get("budget")
                if budget:
                    self.cli_state["current_tokens"] = budget.get("total", 0)
                    win = budget.get("window") or self.cli_state["current_window"]
                    self.cli_state["current_window"] = win
                    frac = budget.get("fraction")
                    if not frac and win:
                        frac = self.cli_state["current_tokens"] / win
                    self.cli_state["current_fraction"] = frac or 0.0
                    status.update_state(self.cli_state)
                    self._refresh_side_panel()
                if event.get("type") == "sandbox_update":
                    self.cli_state["sandbox_id"] = event.get("content", "")
                    self._refresh_side_panel()
                if event.get("type") in ("tool_start", "tool_end"):
                    self._update_exec_panel(event)
                conv.render_event(event)

            self.runtime.run_manager.mark_success(ctx.run_id)

        except Exception as exc:
            from rich.text import Text
            conv.write(Text(f"✗ {exc}", style=theme.ACCENT_WARN))
            try:
                self.runtime.run_manager.mark_failed(ctx.run_id, str(exc))
            except Exception:
                pass
        finally:
            self.cli_state["_running"] = False
            self.remove_class("running")
            status.update_state(self.cli_state)
            self._refresh_side_panel()
            self._update_exec_panel(None)
            # 每轮结束后重新聚焦输入框，保证用户可继续输入
            self._focus_conv_input()

    def _update_exec_panel(self, event: Any) -> None:
        """Update execution panel with current activity info."""
        try:
            panel = self.query_one("#exec-panel", Static)
        except Exception:
            return
        if event is None:
            panel.update("")
            return
        elapsed = time.monotonic() - getattr(self, "_run_start_time", time.monotonic())
        mins = int(elapsed // 60)
        secs = int(elapsed % 60)
        tool_name = event.get("tool_name") or ""
        if event.get("type") == "tool_start":
            panel.update(f"● {tool_name} · {mins}m{secs:02d}s · Esc cancel")
        elif event.get("type") == "tool_end":
            panel.update(f"✓ {tool_name} · {mins}m{secs:02d}s")
            self._flush_steer_queue()

    def _queue_steer(self, text: str) -> None:
        """运行中插话：真实入队（real-steer），SteerMiddleware 在下一模型步注入。

        此前实现只打印不注入（display-only）——已在 real-steer 中替换。
        """
        from engram.backend.agents.middlewares.steer_queue import get_steer_queues

        get_steer_queues().put(self.runtime.thread_id, text)
        from rich.text import Text
        conv = self.query_one(ConversationLog)
        conv.write(Text(f"⚡ Steer queued: {text[:80]}", style="dim"))

    def _flush_steer_queue(self) -> None:
        """占位保留（real-steer 后注入反馈由 steer_injected 事件驱动）。"""

    def _build_stream_config(self, ctx: Any) -> dict:
        from engram.backend.app.cli.main import _build_stream_config
        # cli_state 携带 /skill override 与三旋钮（/rounds /effort /window）——
        # 与 CLI 主循环同一合并语义（此前委托丢弃 cli_state，TUI 设置纯摆设）。
        return _build_stream_config(self.runtime, ctx, self.cli_state)
