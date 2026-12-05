"""EngramTUI — 全屏 TUI 应用（textual）。

双状态布局：
- **欢迎态**（``welcome-mode``）：logo 居中 + 副标题 + 居中输入框 + 一行提示。
- **对话态**（``conversation-mode``）：左侧对话列（滚动区 + 底部深灰蒙版输入 box + 细状态行），
  终端足够宽时右侧显示可交互会话信息面板（Context/Compact/MCP/版本）。

首次提交输入时从欢迎态切换到对话态。``engram`` 启动此 TUI；``engram cli`` 回退旧 CLI。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

from rich.markdown import Markdown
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
from engram.backend.app.client.gateway_client import (
    AsyncGatewayClient,
    GatewayClientError,
    GatewayStreamIncompleteError,
    sse_frame_to_stream_event,
)
from engram.backend.app.tui.completion_host import CompletionHost
from engram.backend.app.tui.suggestion_popup import SuggestionPopup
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

    def __init__(
        self,
        *,
        gateway_url: str | None = None,
        gateway_token: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        user_id: str = "default-user",
        gateway_client: Any = None,
        async_gateway_client: Any = None,
        is_remote_gateway: bool = False,
    ) -> None:
        super().__init__()
        self._gateway_url = (gateway_url or "").rstrip("/") or None
        self._gateway_token = gateway_token
        self._is_remote_gateway = is_remote_gateway
        self._user_id = user_id
        self.provider = provider
        self.model = model
        self._first_input = True
        self._startup_warnings_flushed = False
        self._startup_warnings: list[str] = []
        self.draft = DraftState()
        # 驾驶舱状态：完全以 Gateway 为唯一状态与执行后端
        self.active_thread_id: str = ""
        self.active_thread_title: str = "会话 1"
        self._thread_count = 1
        self._gateway = gateway_client or GatewayClient(
            base_url=self._gateway_url,
            token=self._gateway_token,
        )
        self._async_gateway: Any = async_gateway_client
        self._owns_async_gateway = async_gateway_client is None
        self._gateway_session_id: str | None = None
        self._active_run_id: str | None = None
        self.cli_state: dict[str, Any] = {
            "pending_expert_mode": None,
            "pending_report": None,
            "pending_mcp_reload": None,
            "pending_model_switch": None,
            "skill_override": [],
            "max_loop_steps": None,
            "reasoning_effort": None,
            "context_window": None,
            "default_max_loop_steps": 20,
            "mode": "default",
            "model": model or "connecting...",
            "provider": provider or "",
            "current_tokens": 0,
            "current_fraction": 0.0,
            "current_window": 128000,
            "mcp_count": 0,
            "msg_count": 0,
            "sandbox_id": "",
            "mcp_servers": [],
            "skills": [],
            "available_models": [],
            "tools": [],
            "_running": False,
        }
        self.registry = get_registry()

    def _get_async_gateway(self) -> AsyncGatewayClient:
        if self._async_gateway is None:
            token = self._gateway_token
            if token is None and hasattr(self._gateway, "_resolve_token"):
                token = self._gateway._resolve_token()
            base_url = self._gateway_url or getattr(self._gateway, "base", "http://127.0.0.1:8000")
            self._async_gateway = AsyncGatewayClient(base_url, token=token)
            self._owns_async_gateway = True
        return self._async_gateway

    async def on_unmount(self) -> None:
        if self._owns_async_gateway and self._async_gateway is not None:
            try:
                await self._async_gateway.aclose()
            except Exception:
                pass
            self._async_gateway = None

    def _input_info(self) -> str:
        model = self.cli_state["model"]
        provider = self.cli_state.get("provider") or ""
        base = f"■ Build · {model}"
        return f"{base}  {provider}" if provider else base

    # ---- 补全宿主数据源（command-completion；全部来自 Gateway /status 缓存）----

    def _skill_names(self) -> list[str]:
        skills = self.cli_state.get("skills") or []
        return [str(s["name"]) for s in skills if isinstance(s, dict) and s.get("name")]

    def _provider_names(self) -> list[str]:
        models = self.cli_state.get("available_models") or []
        return [str(m["provider"]) for m in models if isinstance(m, dict) and m.get("provider")]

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
        self._load_gateway_status()
        self.query_one("#welcome-input", ConversationInput).focus()

    def _emit_startup_warnings(self) -> None:
        warnings = list(self._startup_warnings)
        if not warnings:
            return
        try:
            self.notify("\n".join(f"⚠ {w}" for w in warnings), severity="warning", timeout=8)
        except Exception:
            pass

    def _flush_startup_warnings_to_conv(self) -> None:
        if self._startup_warnings_flushed:
            return
        warnings = list(self._startup_warnings)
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
        """Cancel current run: notify Gateway POST /sessions/{id}/cancel + stop local SSE stream."""
        conv = self.query_one(ConversationLog)
        label = "interrupted" if action == "interrupt" else "abandoned"
        conv.write(Text(f"⏹ Run {label} by user.", style=theme.ACCENT_WARN))
        if self._gateway_session_id:
            self._send_gateway_cancel(self._gateway_session_id)
        worker = getattr(self, "_research_worker", None)
        if worker is not None and worker.is_running:
            worker.cancel()
        self.cli_state["_running"] = False
        self.remove_class("running")
        self.query_one(StatusBar).update_state(self.cli_state)
        self._update_exec_panel(None)
        self._focus_conv_input()

    @work(exclusive=False, group="cancel")
    async def _send_gateway_cancel(self, session_id: str) -> None:
        try:
            await self._get_async_gateway().cancel(session_id)
        except Exception:
            pass

    def _sync_mcp_ui_state(
        self,
        *,
        servers: list[dict[str, Any]] | None = None,
        mcp_tool_count: int | None = None,
    ) -> None:
        """同步更新 cli_state 的 MCP 工具数与 server 列表、欢迎页提示与侧边栏。"""
        if servers is None or mcp_tool_count is None:
            data = self._gateway.list_mcp_servers() if self._gateway else None
            if isinstance(data, dict):
                servers = list(data.get("servers") or [])
                mcp_tool_count = int(data.get("mcp_tool_count", 0) or 0)
        count = int(mcp_tool_count or 0)
        self.cli_state["mcp_count"] = count
        if servers is not None:
            self.cli_state["mcp_servers"] = list(servers)
        try:
            self._apply_mcp_count(count)
        except Exception:
            self._refresh_side_panel()

    @work(thread=True, exclusive=True, group="status")
    def _load_gateway_status(self) -> None:
        data = self._gateway.status() if self._gateway else None
        self.call_from_thread(self._apply_gateway_status, data)

    def _apply_gateway_status(self, data: dict[str, Any] | None) -> None:
        if isinstance(data, dict):
            if not self.model and data.get("model"):
                self.cli_state["model"] = str(data["model"])
            if not self.provider and data.get("provider"):
                self.cli_state["provider"] = str(data["provider"])
            if data.get("mode"):
                self.cli_state["mode"] = "expert" if data["mode"] == "expert" else "default"
            if data.get("context_window"):
                self.cli_state["current_window"] = int(data["context_window"])
            if data.get("default_max_loop_steps"):
                self.cli_state["default_max_loop_steps"] = int(data["default_max_loop_steps"])
            self.cli_state["mcp_count"] = int(data.get("mcp_tool_count", 0) or 0)
            self.cli_state["mcp_servers"] = list(data.get("mcp") or [])
            self.cli_state["skills"] = list(data.get("skills") or [])
            self.cli_state["available_models"] = list(data.get("models") or [])
            self.cli_state["tools"] = list(data.get("tools") or [])
            if "reasoning_effort_supported" in data:
                self.cli_state["reasoning_effort_supported"] = data["reasoning_effort_supported"]
            self._startup_warnings = [str(w) for w in (data.get("startup_warnings") or [])]
            self._emit_startup_warnings()
            try:
                subtitle = f"v1.0.0 · {self.cli_state['mode']} · {self.cli_state['model']}"
                self.query_one("#subtitle", Static).update(subtitle)
            except Exception:
                pass
            try:
                self.query_one("#input-info", Static).update(self._input_info())
                self.query_one(StatusBar).update_state(self.cli_state)
            except Exception:
                pass
        self._apply_mcp_count(int(self.cli_state.get("mcp_count", 0) or 0))

    def _apply_mcp_count(self, count: int) -> None:
        tip = self.query_one("#tip", Static)
        mcp_hint = f"{count} MCP tools" if count else "no MCP tools"
        warn_hint = (
            f"  ·  ⚠ {len(self._startup_warnings)} startup warning(s)"
            if self._startup_warnings
            else ""
        )
        remote_hint = "  ·  remote gateway" if self._is_remote_gateway else ""
        tip.update(
            f"{mcp_hint}{warn_hint}{remote_hint}  ·  Shift+拖动选取复制  ·  /help 命令  ·  Ctrl+C 退出"
        )
        self._refresh_side_panel()

    def action_clear_screen(self) -> None:
        if self.has_class("conversation-mode"):
            self.query_one(ConversationLog).clear()

    def action_toggle_mcp_panel(self) -> None:
        """Ctrl+N 弹出/收起 MCP 管理面板（经由 Gateway /mcp/* 端点）。"""
        if isinstance(self.screen, McpPanel):
            self.pop_screen()
        else:
            self.push_screen(McpPanel(self._gateway), self._on_mcp_panel_closed)

    def _on_mcp_panel_closed(self, _result: Any = None) -> None:
        self._refresh_mcp_state_worker()

    @work(thread=True, exclusive=True, group="mcp_sync")
    def _refresh_mcp_state_worker(self) -> None:
        data = self._gateway.list_mcp_servers() if self._gateway else None
        if isinstance(data, dict):
            self.call_from_thread(
                self._sync_mcp_ui_state,
                servers=list(data.get("servers") or []),
                mcp_tool_count=int(data.get("mcp_tool_count", 0) or 0),
            )

    # ---- 研究驾驶舱（tui-research-cockpit） ----

    def _register_gateway_session(self, thread_id: str | None = None, title: str | None = None) -> None:
        """在 Gateway 创建或绑定当前会话（同步接口，供测试与新建会话调用）。"""
        if self._gateway_session_id:
            return
        try:
            record = self._gateway.create_session(
                thread_id=thread_id or self.active_thread_id or None,
                title=title or self.active_thread_title,
                user_id=self._user_id,
            )
        except Exception:
            record = None
        if isinstance(record, dict) and record.get("session_id"):
            self._gateway_session_id = str(record["session_id"])
            self.active_thread_id = str(record.get("thread_id") or self.active_thread_id)
            self.cli_state["session_id"] = self._gateway_session_id
            self.cli_state["thread_id"] = self.active_thread_id

    async def _ensure_gateway_session_async(self) -> str:
        """确保当前会话已在 Gateway 注册，返回 session_id。"""
        if self._gateway_session_id:
            return self._gateway_session_id
        record = await self._get_async_gateway().create_session(
            user_id=self._user_id,
            thread_id=self.active_thread_id or None,
            metadata={"title": self.active_thread_title},
        )
        sid = str(record["session_id"])
        self._gateway_session_id = sid
        self.active_thread_id = str(record.get("thread_id") or self.active_thread_id)
        self.cli_state["session_id"] = sid
        self.cli_state["thread_id"] = self.active_thread_id
        return sid

    def action_session_switcher(self) -> None:
        """Ctrl+K：会话切换器（Gateway /sessions 为唯一数据源）。"""
        if isinstance(self.screen, SessionSwitcher):
            self.pop_screen()
        else:
            self.push_screen(
                SessionSwitcher(
                    self._gateway,
                    self._user_id,
                    active_session_id=self._gateway_session_id,
                ),
                self._on_session_picked,
            )

    def _on_session_picked(self, result: Any) -> None:
        if result is None:
            return
        self._enter_conversation_mode()
        if result == "__new__":
            self._thread_count += 1
            self.active_thread_id = ""
            self.active_thread_title = f"会话 {self._thread_count}"
            self._gateway_session_id = None
            self._register_gateway_session()
            conv = self.query_one(ConversationLog)
            conv.clear()
            tid_label = self.active_thread_id or "(pending)"
            conv.write(Text(
                f"◈ 新会话已创建（thread {tid_label}）——从空对话开始",
                style=theme.ACCENT_BRAND,
            ))
            self._focus_conv_input()
            return
        record = result if isinstance(result, dict) else None
        if record is None:
            return
        self.active_thread_id = str(record.get("thread_id") or "")
        self.active_thread_title = str(
            (record.get("metadata") or {}).get("title") or f"会话 {str(record['session_id'])[:8]}",
        )
        self._gateway_session_id = str(record["session_id"])
        self.cli_state["session_id"] = self._gateway_session_id
        self.cli_state["thread_id"] = self.active_thread_id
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
        """经由 Gateway GET /sessions/{id}/messages 加载并回放历史消息。"""
        conv = self.query_one(ConversationLog)
        conv.clear()
        conv.write(Text(
            f"◈ 会话「{self.active_thread_title}」（thread {self.active_thread_id}）",
            style=theme.ACCENT_BRAND,
        ))
        if not self._gateway_session_id:
            conv.write(Text("（空会话）", style="dim"))
            self._focus_conv_input()
            return
        try:
            messages = await self._get_async_gateway().get_messages(self._gateway_session_id)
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
        """Ctrl+G：Memory 面板（绑定当前用户分区 self._user_id）。"""
        if isinstance(self.screen, MemoryPanel):
            self.pop_screen()
        else:
            self.push_screen(MemoryPanel(self._gateway, self._user_id))

    def action_inspector(self) -> None:
        """Ctrl+U：Inspector（模型/模式/能力 + Context 预算）。"""
        if isinstance(self.screen, InspectorPanel):
            self.pop_screen()
        else:
            self.push_screen(InspectorPanel(self._gateway, self.cli_state))

    def action_toggle_settings(self) -> None:
        """Ctrl+B 弹出/收起配置面板（编辑本机 .env，绝不写入远端 Gateway）。"""
        from pathlib import Path
        from engram.backend.app.tui.settings_screen import SettingsScreen

        if isinstance(self.screen, SettingsScreen):
            self.pop_screen()
        else:
            if self._is_remote_gateway:
                self.notify(
                    "当前连接远端 Gateway：Ctrl+B 仅修改本机 .env，不会修改远端服务端配置。",
                    severity="warning",
                    timeout=6,
                )
            env_path = Path(__file__).parents[4] / ".env"
            if not env_path.exists():
                conv = self.query_one(ConversationLog)
                conv.write(Text(".env not found — run `engram init` on this host first.", style="dim"))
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

        # 首次输入：从欢迎态切换到对话态（异步注册会话，不阻塞 Textual 事件循环）
        if self._first_input:
            self._enter_conversation_mode()
            if not text.startswith("/"):
                try:
                    await self._ensure_gateway_session_async()
                except Exception:
                    pass

        # / 命令
        if text.startswith("/"):
            self._handle_command(text)
            return

        # 意图识别（纯文本检测，不依赖客户端 AppRuntime）
        from engram.backend.agents.intent import default_intent_tree
        intent_tree = default_intent_tree(report_handler=self._handle_report_intent)
        if intent_tree.detect_and_dispatch(text, None):
            pending_report = self.cli_state.get("pending_report")
            if pending_report is not None:
                self.cli_state["pending_report"] = None
                self._trigger_report(pending_report)
            return

        # 研究流：先等上一轮 worker 真正取消，避免并发打同一会话触发 409
        await self._stop_previous_research()
        self._research_worker = self._run_research(text)

    async def _stop_previous_research(self) -> None:
        """取消并等待上一轮 research worker 完全退出。"""
        worker = getattr(self, "_research_worker", None)
        if worker is None or not worker.is_running:
            return
        worker.cancel()
        try:
            await worker.wait()
        except Exception:
            pass

    def _handle_command(self, cmd: str) -> None:
        """处理 / 命令（全部通过 Gateway 客户端与会话级状态生效）。"""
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
            cmd,
            temp_console,
            _MockRenderer(),
            self.cli_state,
            self._gateway,
            session_id=self._gateway_session_id,
            thread_id=self.active_thread_id,
            is_remote_gateway=self._is_remote_gateway,
        )

        output = buf.getvalue().strip()
        if output:
            conv.write(Text(output))

        if should_exit:
            self.exit()

        # /guide：打开本机 .env 分步配置向导
        pending_guide = self.cli_state.get("pending_guide")
        if pending_guide is not None:
            self.cli_state["pending_guide"] = None
            if self._is_remote_gateway:
                self.notify(
                    "当前连接远端 Gateway：/guide 仅修改本机 .env，不会修改远端服务端配置。",
                    severity="warning",
                    timeout=6,
                )
            self.push_screen(GuideScreen(Path(__file__).resolve().parents[4] / ".env"))

        # /expert /default：切换本会话执行模式（按请求传给 Gateway，不改全局默认）
        pending = self.cli_state.get("pending_expert_mode")
        if pending is not None:
            self.cli_state["pending_expert_mode"] = None
            self.cli_state["mode"] = "expert" if pending else "default"
            self.query_one("#input-info", Static).update(self._input_info())
            self.query_one(StatusBar).update_state(self.cli_state)
            self._refresh_side_panel()

        # /model <provider> [model]：切换本会话模型路由（按请求传给 Gateway）
        pending_model = self.cli_state.get("pending_model_switch")
        if pending_model is not None:
            self.cli_state["pending_model_switch"] = None
            prov, mod = pending_model
            self.provider = prov
            self.model = mod
            self.cli_state["provider"] = prov or ""
            if mod:
                self.cli_state["model"] = mod
            self.query_one("#input-info", Static).update(self._input_info())
            self.query_one(StatusBar).update_state(self.cli_state)
            self._refresh_side_panel()

        pending_report = self.cli_state.get("pending_report")
        if pending_report is not None:
            self.cli_state["pending_report"] = None
            self._trigger_report(pending_report)

        if self.cli_state.get("pending_mcp_reload"):
            self.cli_state["pending_mcp_reload"] = None
            self._reload_mcp_via_gateway()

    @work(exclusive=True, group="mcp_reload")
    async def _reload_mcp_via_gateway(self) -> None:
        conv = self.query_one(ConversationLog)
        try:
            res = await self._get_async_gateway().reload_mcp()
            self._sync_mcp_ui_state(
                servers=res.get("servers"),
                mcp_tool_count=res.get("mcp_tool_count"),
            )
            count = int(res.get("mcp_tool_count", 0) or 0)
            conv.write(Text(f"✓ MCP tools reloaded ({count} MCP tools)", style="green"))
        except Exception as exc:
            conv.write(Text(f"✗ MCP reload failed: {exc}", style=theme.ACCENT_WARN))

    def _handle_report_intent(self, intent: Any, rt: Any) -> bool:
        topic = intent.payload.get("topic", "") if getattr(intent, "payload", None) else ""
        self.cli_state["pending_report"] = topic or ""
        return True

    @work(exclusive=True, group="report")
    async def _trigger_report(self, topic: str) -> None:
        conv = self.query_one(ConversationLog)
        conv.write(Text(f"Generating report{' on: ' + topic if topic else ''}...", style="cyan"))
        try:
            sid = await self._ensure_gateway_session_async()
            result = await self._get_async_gateway().generate_report(sid, topic=topic or None)
            final_report = str(result.get("final_report") or "")
            if final_report:
                conv.write(Markdown(final_report))
                conv.write("")
            artifact_path = result.get("artifact_path")
            where = f" → {artifact_path}" if artifact_path else ""
            conv.write(Text(f"Report generated{where}", style="green"))
        except Exception as exc:
            conv.write(Text(f"Report failed: {exc}", style="red"))

    @work(exclusive=True, group="research")
    async def _run_research(self, question: str) -> None:
        """流式对话/研究——经由 AsyncGatewayClient SSE 消费并渲染。"""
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
            sid = await self._ensure_gateway_session_async()
            is_expert = self.cli_state.get("mode") == "expert"
            endpoint = "research" if is_expert else "chat"
            client = self._get_async_gateway()

            async for frame in client.stream_execution(
                sid,
                message=question,
                endpoint=endpoint,
                expert_mode=is_expert,
                provider=self.provider,
                model=self.model,
                skill_override=list(self.cli_state.get("skill_override") or []) or None,
                max_loop_steps=self.cli_state.get("max_loop_steps"),
                reasoning_effort=self.cli_state.get("reasoning_effort"),
                context_window=self.cli_state.get("context_window"),
            ):
                if frame.event == "run_started":
                    if frame.data.get("run_id"):
                        self._active_run_id = str(frame.data["run_id"])
                    continue
                if frame.event == "buffer_truncated":
                    conv.write(Text(
                        "⚠ 事件流缓冲已裁剪，正在从网关消息与 Run 快照刷新最新状态...",
                        style=theme.ACCENT_WARN,
                    ))
                    try:
                        runs = await client.get_runs(sid)
                        if runs:
                            latest = runs[-1]
                            conv.write(Text(
                                f"最新 Run：{latest.get('run_id', '?')} ({latest.get('status', '?')})",
                                style="dim",
                            ))
                    except Exception:
                        pass
                    self._load_thread_history()
                    break
                if frame.event == "cancelled":
                    conv.write(Text("⏹ Run cancelled by gateway.", style=theme.ACCENT_WARN))
                    break

                event = sse_frame_to_stream_event(frame)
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

        except asyncio.CancelledError:
            raise
        except GatewayStreamIncompleteError as exc:
            conv.write(Text(
                f"⚠ 流式连接提前中断（{exc}）——请查看 Run 面板或切换会话刷新快照。",
                style=theme.ACCENT_WARN,
            ))
        except GatewayClientError as exc:
            conv.write(Text(f"✗ Gateway error: {exc}", style=theme.ACCENT_WARN))
        except Exception as exc:
            conv.write(Text(f"✗ {exc}", style=theme.ACCENT_WARN))
        finally:
            self.cli_state["_running"] = False
            self._active_run_id = None
            self.remove_class("running")
            status.update_state(self.cli_state)
            self._refresh_side_panel()
            self._update_exec_panel(None)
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

    def _queue_steer(self, text: str) -> None:
        """运行中插话：经由 Gateway POST /sessions/{id}/steer 投递。"""
        conv = self.query_one(ConversationLog)
        if not self._gateway_session_id:
            conv.write(Text("✗ 无法插话：当前会话尚未注册", style=theme.ACCENT_WARN))
            return
        conv.write(Text(f"⚡ Steer queued: {text[:80]}", style="dim"))
        self._send_gateway_steer(self._gateway_session_id, text)

    @work(exclusive=False, group="steer")
    async def _send_gateway_steer(self, session_id: str, text: str) -> None:
        try:
            await self._get_async_gateway().steer(session_id, message=text)
        except Exception as exc:
            try:
                self.query_one(ConversationLog).write(
                    Text(f"✗ Steer 投递失败: {exc}", style=theme.ACCENT_WARN)
                )
            except Exception:
                pass
