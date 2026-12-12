"""EngramTUI — 全屏 TUI 应用（textual）。

双状态布局：
- **欢迎态**（``welcome-mode``）：logo 居中 + 副标题 + 居中输入框 + 一行提示。
- **对话态**（``conversation-mode``）：左侧对话列（滚动区 + 底部深灰蒙版输入 box + 细状态行），
  终端足够宽时右侧显示可交互会话信息面板（Context/Compact/MCP/版本）。

首次提交输入时从欢迎态切换到对话态。``engram`` 启动此 TUI；``engram cli`` 回退旧 CLI。
"""

from __future__ import annotations

import asyncio
import re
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
from engram.backend.app.cli.commands import (
    build_report_summary_panel,
    get_registry,
    handle_command,
    parse_report_arg,
)
from engram.backend.app.client.gateway_client import (
    AsyncGatewayClient,
    GatewayClientError,
    GatewayStreamIncompleteError,
    sse_frame_to_stream_event,
)
from engram.backend.app.i18n import get_locale, t
from engram.backend.app.tui.clipboard import copy_text_to_clipboard
from engram.backend.app.tui.completion_host import CompletionHost
from engram.backend.app.tui.spec_header import SpecHeader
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
from engram.backend.app.tui.expand_drawer import ExpandDrawer
from engram.backend.app.tui.mcp_panel import McpPanel
from engram.backend.app.tui.side_panel import SidePanel
from engram.backend.app.tui.status_bar import StatusBar

# 宽屏阈值：>= 此列数时展开右侧会话信息面板（仅全屏/极宽终端触发）。
_WIDE_THRESHOLD = 160
_RECONNECT_BACKOFF_STEPS = (2.0, 4.0, 8.0, 15.0, 30.0)
_LOCAL_SYNC_COMMANDS = frozenset({
    "/exit",
    "/quit",
    "/help",
    "/clear",
    "/expert",
    "/default",
    "/rounds",
    "/effort",
    "/window",
    "/guide",
    "/prompt",
    "/lang",
    "/subagent",
})
_REMOVED_SKILL_SUBS = frozenset({
    "enable",
    "disable",
    "install",
    "search",
    "health",
    "history",
    "eval-history",
    "capture",
})
_PULSE_FRAMES = ("[■□□□]", "[□■□□]", "[□□■□]", "[□□□■]")
_SPINNER_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")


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
        color: {theme.ACCENT_USER};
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
        border: heavy {theme.BORDER};
        background: {theme.SURFACE};
        color: {theme.TEXT_PRIMARY};
        padding: 0 1;
    }}
    WelcomeView > InputRow > #welcome-input:focus {{
        border: heavy {theme.BORDER_FOCUS};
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

        def __init__(self, input: "ConversationInput | DraftSummary", value: str) -> None:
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
        border: solid {theme.BORDER};
        padding: 0 2;
        color: {theme.TEXT_PRIMARY};
    }}
    DraftSummary:focus {{
        border: solid {theme.BORDER_FOCUS};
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
        if isinstance(self.app, EngramTUI):
            self.app.open_draft_editor()

    def action_clear_draft(self) -> None:
        if isinstance(self.app, EngramTUI):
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
    DraftEditor {{ align: center middle; background: {theme.BG} 65%; }}
    DraftEditor > #draft-editor-box {{
        width: 90%; height: 80%; background: {theme.SURFACE};
        border: solid {theme.BORDER_FOCUS}; padding: 1 2;
    }}
    DraftEditor #draft-editor-input {{ height: 1fr; border: none; background: {theme.BG}; }}
    DraftEditor #draft-editor-actions {{ height: 3; align: right middle; }}
    """

    def __init__(self, text: str) -> None:
        super().__init__()
        self._text = text

    def compose(self) -> ComposeResult:
        with Container(id="draft-editor-box"):
            yield Static(t("draft.editor_title"))
            yield TextArea(self._text, soft_wrap=True, id="draft-editor-input")
            with Horizontal(id="draft-editor-actions"):
                yield Button(t("draft.keep"), id="draft-cancel")
                yield Button(t("draft.send"), variant="primary", id="draft-send")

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
    """底部混凝土输入框——锐角 90° 边框 + 重型安全橙左边框。"""

    DEFAULT_CSS = f"""
    InputBox {{
        height: auto;
        background: {theme.SURFACE};
        border: solid {theme.BORDER};
        border-left: heavy {theme.ACCENT_USER};
        padding: 0 2;
        margin: 0 2 0 2;
    }}
    InputBox:focus-within {{
        border: solid {theme.BORDER_FOCUS};
        border-left: heavy {theme.BORDER_FOCUS};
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
        height: auto;
        min-height: 3;
        color: {theme.TEXT_SECONDARY};
        background: {theme.SURFACE};
        border: solid {theme.BORDER};
        padding: 0 2;
        margin: 0 2;
        display: none;
    }}
    EngramTUI.conversation-mode.running #exec-panel {{ display: block; }}

    #subagent-strip {{
        height: auto;
        max-height: 7;
        color: {theme.TEXT_SECONDARY};
        background: {theme.SURFACE};
        border-left: heavy {theme.ACCENT_BRAND};
        padding: 0 2;
        margin: 0 2;
        display: none;
    }}
    EngramTUI.conversation-mode #subagent-strip.visible {{ display: block; }}

    /* ---- Industrial Brutalism Global Widget Overrides (zero blue leakage) ---- */
    LoadingIndicator {{
        color: {theme.ACCENT_BRAND};
        background: {theme.SURFACE};
    }}
    Button, Button.-style-default {{
        background: {theme.SURFACE_ALT};
        color: {theme.TEXT_PRIMARY};
        border: solid {theme.BORDER};
    }}
    Button:hover, Button.-style-default:hover {{
        background: {theme.SURFACE_ELEVATED};
        border: solid {theme.BORDER_FOCUS};
    }}
    Button:focus, Button.-style-default:focus {{
        border: solid {theme.BORDER_FOCUS};
    }}
    Button.-primary, Button.-style-default.-primary {{
        background: {theme.ACCENT_ORANGE};
        color: {theme.BG};
        border: solid {theme.ACCENT_BRAND};
    }}
    Button.-primary:hover, Button.-style-default.-primary:hover {{
        background: {theme.ACCENT_BRAND};
        color: {theme.BG};
        border: solid {theme.ACCENT_BRAND};
    }}
    ExpandDrawer Button.drawer-tab,
    ExpandDrawer Button.-style-default.drawer-tab {{
        height: 1;
        min-width: 1;
        width: auto;
        border: none;
        background: {theme.SURFACE_ALT};
        color: {theme.TEXT_SECONDARY};
        padding: 0 1;
        margin: 0 1 0 0;
    }}
    ExpandDrawer Button.drawer-tab:hover,
    ExpandDrawer Button.-style-default.drawer-tab:hover {{
        border: none;
        background: {theme.SURFACE_ELEVATED};
        color: {theme.TEXT_PRIMARY};
    }}
    ExpandDrawer Button.drawer-tab:focus,
    ExpandDrawer Button.-style-default.drawer-tab:focus {{
        border: none;
    }}
    ExpandDrawer Button.drawer-tab.-active,
    ExpandDrawer Button.-style-default.drawer-tab.-active {{
        border: none;
        background: {theme.ACCENT_BRAND};
        color: {theme.BG};
        text-style: bold;
    }}
    ExpandDrawer Button.drawer-tab.-active:hover,
    ExpandDrawer Button.-style-default.drawer-tab.-active:hover {{
        border: none;
        background: {theme.ACCENT_ORANGE};
        color: {theme.BG};
        text-style: bold;
    }}
    ListView > ListItem.-highlight {{
        background: {theme.SURFACE_ALT};
        color: {theme.TEXT_PRIMARY};
    }}
    ListView:focus > ListItem.-highlight {{
        background: {theme.ACCENT_BRAND};
        color: {theme.BG};
        text-style: bold;
    }}
    Select {{
        background: {theme.SURFACE};
        color: {theme.TEXT_PRIMARY};
    }}
    Select:focus > SelectCurrent {{
        border: solid {theme.BORDER_FOCUS};
        background: {theme.SURFACE_ALT};
    }}
    Select > SelectOverlay {{
        background: {theme.SURFACE};
        border: solid {theme.BORDER_FOCUS};
        color: {theme.TEXT_PRIMARY};
    }}
    Select > SelectOverlay > .option-list--option-highlighted {{
        background: {theme.ACCENT_BRAND};
        color: {theme.BG};
    }}
    Switch {{
        border: solid {theme.BORDER};
        background: {theme.SURFACE};
    }}
    Switch:focus {{
        border: solid {theme.BORDER_FOCUS};
    }}
    Switch.-on > .switch--slider {{
        color: {theme.ACCENT_SUCCESS};
    }}
    Input:focus {{
        border: solid {theme.BORDER_FOCUS};
    }}
    Toast {{
        background: {theme.SURFACE_ALT};
        color: {theme.TEXT_PRIMARY};
        border-left: heavy {theme.ACCENT_BRAND};
    }}
    Toast.-information {{
        border-left: heavy {theme.ACCENT_SUCCESS};
    }}
    Toast.-warning {{
        border-left: heavy {theme.ACCENT_WARN};
    }}
    Toast.-error {{
        border-left: heavy {theme.ACCENT_ERROR};
    }}
    """

    BINDINGS = [
        Binding("ctrl+c", "quit", "Quit", show=False),
        Binding("ctrl+l", "clear_screen", "Clear", show=False),
        Binding("escape", "cancel_run", "Cancel", show=False, priority=True),
        Binding("ctrl+e", "toggle_expand_drawer", "Expand", show=True, priority=True),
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
        self._active_task_kind: str | None = None  # "research" | "command" | None
        self._active_command_worker: Any = None
        self._research_worker: Any = None
        self._reconnect_attempt: int = 0
        self._reconnect_timer: Any = None
        self._telemetry_timer: Any = None
        self._telemetry_tick: int = 0
        self._exec_state: dict[str, Any] | None = None
        self._active_subagents: dict[str, dict[str, Any]] = {}
        self._run_start_time: float | None = None
        self._last_copied_selection: str = ""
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
            "subagent_policy": "auto",
            "mode": "default",
            "model": model or "connecting...",
            "provider": provider or "",
            "current_tokens": 0,
            "current_fraction": 0.0,
            "current_window": 128000,
            "mcp_count": 0,
            "msg_count": 0,
            "sandbox_id": "",
            "sandbox_configured": False,
            "gateway_state": "connecting",
            "gateway_error": "",
            "mcp_servers": [],
            "skills": [],
            "available_models": [],
            "tools": [],
            "multiagent": {},
            "user_id": user_id,
            "current_round": 0,
            "max_rounds": 0,
            "_running": False,
            "_running_label": "",
            "_run_start_time": None,
            "_telemetry_tick": 0,
        }
        self.registry = get_registry()

    def _get_async_gateway(self) -> AsyncGatewayClient:
        if self._async_gateway is None:
            token = self._gateway_token
            if token is None and hasattr(self._gateway, "_resolve_token"):
                token = self._gateway._resolve_token()
            base_url = str(self._gateway_url or getattr(self._gateway, "base", "http://127.0.0.1:8000"))
            self._async_gateway = AsyncGatewayClient(base_url, token=token)
            self._owns_async_gateway = True
        return self._async_gateway

    async def on_unmount(self) -> None:
        self._stop_reconnect_timer()
        self._stop_activity_telemetry_timer()
        if self._owns_async_gateway and self._async_gateway is not None:
            try:
                await self._async_gateway.aclose()
            except Exception:
                pass
            self._async_gateway = None
        if self._gateway is not None and hasattr(self._gateway, "close"):
            try:
                self._gateway.close()
            except Exception:
                pass

    def _welcome_subtitle(self) -> Text:
        mode = str(self.cli_state["mode"]).upper()
        model = str(self.cli_state["model"])
        gw_state = self.cli_state.get("gateway_state", "connecting")
        out = Text()
        out.append(f"[ SYS.V1.0 // {mode} // ", style=theme.ACCENT_USER)
        if gw_state == "online":
            out.append(model, style=theme.TEXT_PRIMARY)
        else:
            status_map = {
                "auth_error": t("status.auth_error"),
                "reconnecting": t("status.reconnecting"),
                "offline": t("status.offline"),
                "connecting": t("status.connecting"),
            }
            label = status_map.get(gw_state, t("status.connecting"))
            if self.model:
                out.append(f"{model} ({label})", style=theme.TEXT_PRIMARY)
            else:
                out.append(label, style=theme.TEXT_PRIMARY)
        out.append(" ]", style=theme.ACCENT_USER)
        return out

    def _input_info(self) -> str:
        model = self.cli_state["model"]
        provider = self.cli_state.get("provider") or ""
        gw_state = self.cli_state.get("gateway_state", "online")
        base = t("input.build_label", model=model)
        if provider:
            base = f"{base}  {provider}"
        if gw_state == "reconnecting":
            base = f"{base}  ·  {t('status.reconnecting')}"
        elif gw_state == "offline":
            base = f"{base}  ·  {t('status.offline')}"
        elif gw_state == "auth_error":
            base = f"{base}  ·  {t('status.auth_error')}"
        elif gw_state == "connecting":
            base = f"{base}  ·  {t('status.connecting')}"
        return base

    # ---- 补全宿主数据源（command-completion；全部来自 Gateway /status 缓存）----

    def _skill_names(self) -> list[str]:
        skills = self.cli_state.get("skills") or []
        return [str(s["name"]) for s in skills if isinstance(s, dict) and s.get("name")]

    def _provider_names(self) -> list[str]:
        models = self.cli_state.get("available_models") or []
        return [str(m["provider"]) for m in models if isinstance(m, dict) and m.get("provider")]

    def compose(self) -> ComposeResult:
        # 欢迎页（logo 居中 + 铭牌副标题 + 输入框 + 提示）
        subtitle = self._welcome_subtitle()
        yield WelcomeView(
            Static(render_logo(), id="logo"),
            Static(subtitle, id="subtitle"),
            InputRow(
                SuggestionPopup(id="welcome-completion"),
                ConversationInput(placeholder=t("welcome.placeholder"), id="welcome-input"),
                DraftSummary(self.draft, id="welcome-summary"),
            ),
            Static("", id="tip"),
        )
        # 对话主体：左对话列 + 右信息面板
        yield Horizontal(
            Vertical(
                SpecHeader(id="conv-header"),
                ConversationLog(),
                ExpandDrawer(id="expand-drawer"),
                Static("", id="exec-panel"),
                InputBox(
                    SuggestionPopup(id="conv-completion"),
                    ConversationInput(
                        placeholder=t("conv.placeholder"),
                        id="conv-input",
                    ),
                    DraftSummary(self.draft, id="conv-summary"),
                    Static("", id="input-info"),
                ),
                Static("", id="subagent-strip"),
                StatusBar(),
                id="main-col",
            ),
            SidePanel(id="side"),
            id="conv-body",
        )

    def on_mount(self) -> None:
        self.register_theme(theme.BRUTALISM_THEME)
        self.theme = theme.BRUTALISM_THEME.name
        self._apply_markdown_theme()
        self.add_class("welcome-mode")
        self._apply_responsive(self.size.width)
        self._refresh_spec_header()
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
        """agent 输出的 Markdown 标题统一改成安全橙系（Industrial Brutalism）。"""
        from rich.theme import Theme
        self.console.push_theme(Theme({
            "markdown.h1": f"bold {theme.ACCENT_BRAND}",
            "markdown.h2": f"bold {theme.ACCENT_BRAND}",
            "markdown.h3": f"bold {theme.ACCENT_USER}",
            "markdown.h4": f"bold {theme.ACCENT_USER}",
            "markdown.h5": theme.ACCENT_BRAND,
            "markdown.h6": theme.ACCENT_USER,
        }))

    def on_resize(self, event: Any) -> None:
        self._apply_responsive(event.size.width)

    def _apply_responsive(self, width: int) -> None:
        if width > 0:
            try:
                self.query_one("#logo", Static).update(render_logo(compact=width < 78))
            except Exception:
                pass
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

    def _refresh_spec_header(self) -> None:
        try:
            self.query_one("#conv-header", SpecHeader).update_state(
                self.cli_state, self.active_thread_title
            )
        except Exception:
            pass

    def refresh_locale_ui(self) -> None:
        """Hot-reload localized UI text, headers, and status bars across TUI."""
        self.cli_state["locale"] = get_locale()
        try:
            self.query_one("#subtitle", Static).update(self._welcome_subtitle())
        except Exception:
            pass
        try:
            self._apply_mcp_count(int(self.cli_state.get("mcp_count", 0) or 0))
        except Exception:
            pass
        try:
            self.query_one("#welcome-input", ConversationInput).placeholder = t("welcome.placeholder")
        except Exception:
            pass
        try:
            self.query_one("#conv-input", ConversationInput).placeholder = t("conv.placeholder")
        except Exception:
            pass
        try:
            self.query_one("#input-info", Static).update(self._input_info())
        except Exception:
            pass
        self._refresh_spec_header()
        try:
            self.query_one(StatusBar).update_state(self.cli_state)
        except Exception:
            pass
        self._refresh_side_panel()
        try:
            self.query_one("#expand-drawer", ExpandDrawer).refresh_locale()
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
        if getattr(self.screen, "selections", None):
            self.screen.clear_selection()
            return
        try:
            drawer = self.query_one("#expand-drawer", ExpandDrawer)
            if drawer.is_open:
                drawer.close()
                self._focus_conv_input()
                return
        except Exception:
            pass
        cmd_worker = getattr(self, "_active_command_worker", None)
        if self._active_task_kind == "command" or (cmd_worker is not None and cmd_worker.is_running):
            if cmd_worker is not None and cmd_worker.is_running:
                cmd_worker.cancel()
            self._active_command_worker = None
            self._active_task_kind = None
            self._stop_activity_telemetry()
            try:
                self.query_one(ConversationLog).write(
                    Text("■ Command cancelled by user.", style=theme.ACCENT_WARN)
                )
            except Exception:
                pass
            self._focus_conv_input()
            return
        worker = getattr(self, "_research_worker", None)
        if not self.cli_state.get("_running") and not (worker is not None and worker.is_running):
            return
        now = time.monotonic()
        last_esc = float(getattr(self, "_last_esc_time", 0.0))
        if now - last_esc < 3.0:
            self._cancel_run(action="rollback")
            self._last_esc_time = 0.0
        else:
            self._cancel_run(action="interrupt")
            self._last_esc_time = now

    def _cancel_run(self, action: str = "interrupt") -> None:
        """Cancel current run: notify Gateway POST /sessions/{id}/cancel + stop local SSE stream."""
        conv = self.query_one(ConversationLog)
        label = "interrupted" if action == "interrupt" else "abandoned"
        conv.write(Text(f"■ Run {label} by user.", style=theme.ACCENT_WARN))
        if self._gateway_session_id:
            self._send_gateway_cancel(self._gateway_session_id)
        worker = getattr(self, "_research_worker", None)
        if worker is not None and worker.is_running:
            worker.cancel()
        if self._active_task_kind == "research":
            self._active_task_kind = None
        self._stop_activity_telemetry()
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
            self._refresh_mcp_state_worker()
            return
        count = int(mcp_tool_count or 0)
        self.cli_state["mcp_count"] = count
        self.cli_state["mcp_servers"] = list(servers)
        try:
            self._apply_mcp_count(count)
        except Exception:
            self._refresh_side_panel()

    def _stop_reconnect_timer(self) -> None:
        timer = getattr(self, "_reconnect_timer", None)
        self._reconnect_timer = None
        if timer is not None:
            try:
                timer.stop()
            except Exception:
                pass

    def _schedule_reconnect(self) -> None:
        self._stop_reconnect_timer()
        if not self.is_running:
            return
        idx = min(self._reconnect_attempt, len(_RECONNECT_BACKOFF_STEPS) - 1)
        delay = _RECONNECT_BACKOFF_STEPS[idx]
        self._reconnect_attempt = min(self._reconnect_attempt + 1, len(_RECONNECT_BACKOFF_STEPS) - 1)
        self._reconnect_timer = self.set_timer(delay, self._trigger_reconnect)

    def _trigger_reconnect(self) -> None:
        self._reconnect_timer = None
        if not self.is_running:
            return
        self._load_gateway_status()

    @work(thread=True, exclusive=True, group="status")
    def _load_gateway_status(self) -> None:
        if not self._gateway:
            return
        data = self._gateway.status()
        error_kind: str | None = None
        error_hint = ""
        if data is None:
            error_kind = getattr(self._gateway, "last_error_kind", None)
            if hasattr(self._gateway, "error_hint"):
                error_hint = self._gateway.error_hint()
        if not self.is_running:
            return
        try:
            # 仅拉取 /status，保持启动停留在 welcome-mode
            self.call_from_thread(
                self._apply_gateway_status,
                data,
                error_kind,
                error_hint,
            )
        except Exception:
            return

    def _apply_gateway_status(
        self,
        data: dict[str, Any] | None,
        error_kind: str | None = None,
        error_hint: str = "",
    ) -> None:
        if isinstance(data, dict):
            self._reconnect_attempt = 0
            self._stop_reconnect_timer()
            self.cli_state["gateway_state"] = "online"
            self.cli_state["gateway_error"] = ""
            if not self.model:
                if self.provider:
                    avail = list(data.get("models") or [])
                    matched = next(
                        (
                            m
                            for m in avail
                            if isinstance(m, dict) and m.get("provider") == self.provider
                        ),
                        None,
                    )
                    if matched and matched.get("model"):
                        self.cli_state["model"] = str(matched["model"])
                    elif data.get("provider") == self.provider and data.get("model"):
                        self.cli_state["model"] = str(data["model"])
                    elif self.cli_state.get("model") == "connecting...":
                        self.cli_state["model"] = f"{self.provider}/default"
                elif data.get("model"):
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
            sandbox_info = data.get("sandbox")
            if isinstance(sandbox_info, dict):
                self.cli_state["sandbox_configured"] = bool(
                    sandbox_info.get("enabled") or sandbox_info.get("use")
                )
            if "reasoning_effort_supported" in data:
                self.cli_state["reasoning_effort_supported"] = data["reasoning_effort_supported"]
            self.cli_state["multiagent"] = dict(data.get("multiagent") or {})
            self._startup_warnings = [str(w) for w in (data.get("startup_warnings") or [])]
            self._emit_startup_warnings()
        else:
            if error_kind == "auth":
                self.cli_state["gateway_state"] = "auth_error"
                self.cli_state["gateway_error"] = error_hint
                self._stop_reconnect_timer()
            else:
                self.cli_state["gateway_state"] = "reconnecting"
                self.cli_state["gateway_error"] = error_hint
                self._schedule_reconnect()

        try:
            self.query_one("#subtitle", Static).update(self._welcome_subtitle())
        except Exception:
            pass
        try:
            self.query_one("#input-info", Static).update(self._input_info())
            self.query_one(StatusBar).update_state(self.cli_state)
        except Exception:
            pass
        self._refresh_spec_header()
        self._apply_mcp_count(int(self.cli_state.get("mcp_count", 0) or 0))

    def on_mouse_down(self, event: events.MouseDown) -> None:
        self._last_copied_selection = ""

    def on_mouse_up(self, event: events.MouseUp) -> None:
        self.call_after_refresh(self._copy_active_selection)

    def _copy_active_selection(self) -> None:
        text = self.screen.get_selected_text() or ""
        if not text and isinstance(self.focused, ConversationInput):
            text = self.focused.selected_text or ""
        if not text:
            self._last_copied_selection = ""
            return
        if text == self._last_copied_selection:
            return
        if copy_text_to_clipboard(text, app=self):
            self._last_copied_selection = text
            self.notify(t("clipboard.copied", count=len(text)), timeout=2)

    def _apply_mcp_count(self, count: int) -> None:
        tip = self.query_one("#tip", Static)
        gw_state = self.cli_state.get("gateway_state", "connecting")
        gw_error = str(self.cli_state.get("gateway_error") or "")
        if gw_state == "auth_error":
            status_hint = f"✕ {gw_error}" if gw_error else t("welcome.tip.auth_error")
        elif gw_state in ("offline", "reconnecting"):
            status_hint = (
                t("welcome.tip.reconnecting", err=gw_error)
                if gw_error
                else t("welcome.tip.reconnecting_plain")
            )
        else:
            mcp_hint = (
                t("welcome.tip.mcp_count", count=count)
                if count
                else t("welcome.tip.no_mcp")
            )
            warn_hint = (
                f"  ·  {t('welcome.tip.warnings', count=len(self._startup_warnings))}"
                if self._startup_warnings
                else ""
            )
            remote_hint = f"  ·  {t('welcome.tip.remote')}" if self._is_remote_gateway else ""
            status_hint = f"{mcp_hint}{warn_hint}{remote_hint}"
        tip.update(f"{status_hint}  ·  {t('welcome.tip.footer')}")
        self._refresh_side_panel()

    def action_clear_screen(self) -> None:
        if self.has_class("conversation-mode"):
            self._close_expand_drawer()
            self.query_one(ConversationLog).clear()

    def _close_expand_drawer(self) -> None:
        try:
            drawer = self.query_one("#expand-drawer", ExpandDrawer)
            if drawer.is_open:
                drawer.close()
        except Exception:
            pass

    def action_toggle_expand_drawer(self) -> None:
        """Ctrl+E: non-blocking toggle for the ExpandDrawer (Report / Thought / Tools)."""
        if isinstance(self.screen, ModalScreen) or len(getattr(self, "screen_stack", [])) > 1:
            return
        if isinstance(self.focused, DraftSummary):
            self.focused.action_edit_draft()
            return
        try:
            conv = self.query_one(ConversationLog)
            drawer = self.query_one("#expand-drawer", ExpandDrawer)
        except Exception:
            return
        has_data = bool(
            conv.state.get("tool_results")
            or conv.state.get("thinking_log")
            or conv.state.get("_thinking_buffer")
            or conv.state.get("recalled_memories")
            or self.cli_state.get("_last_report_markdown")
        )
        if self.has_class("welcome-mode") and not has_data:
            return
        if self.has_class("welcome-mode") and has_data:
            self._enter_conversation_mode()
        opened = drawer.toggle(conv.state, self.cli_state)
        if not opened:
            self._focus_conv_input()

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
        if isinstance(data, dict) and self.is_running:
            try:
                self.call_from_thread(
                    self._sync_mcp_ui_state,
                    servers=list(data.get("servers") or []),
                    mcp_tool_count=int(data.get("mcp_tool_count", 0) or 0),
                )
            except Exception:
                pass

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

    def _reset_session_metrics(self) -> None:
        """切换或新建会话时重置上一会话的用量/沙箱/消息计数指标。"""
        self._active_subagents.clear()
        self._render_subagent_strip()
        self.cli_state["current_tokens"] = 0
        self.cli_state["current_fraction"] = 0.0
        self.cli_state["sandbox_id"] = ""
        self.cli_state["msg_count"] = 0
        self.cli_state["current_round"] = 0
        self.cli_state["max_rounds"] = 0
        try:
            self.query_one(StatusBar).update_state(self.cli_state)
        except Exception:
            pass
        self._refresh_side_panel()

    @work(exclusive=True, group="session_create")
    async def _create_gateway_session_worker(self) -> None:
        try:
            record = await asyncio.to_thread(
                self._gateway.create_session,
                thread_id=self.active_thread_id or None,
                title=self.active_thread_title,
                user_id=self._user_id,
            )
        except Exception:
            record = None
        if isinstance(record, dict) and record.get("session_id"):
            self._gateway_session_id = str(record["session_id"])
            self.active_thread_id = str(record.get("thread_id") or self.active_thread_id)
            self.cli_state["session_id"] = self._gateway_session_id
            self.cli_state["thread_id"] = self.active_thread_id
        conv = self.query_one(ConversationLog)
        conv.clear()
        tid_label = self.active_thread_id or "(pending)"
        conv.write(Text(
            f"◈ 新会话已创建（thread {tid_label}）——从空对话开始",
            style=theme.ACCENT_BRAND,
        ))
        self._focus_conv_input()

    def _exit_to_welcome_mode(self) -> None:
        """Exit conversation mode back to welcome-mode without creating a new session."""
        self._stop_activity_telemetry()
        self._close_expand_drawer()
        self._gateway_session_id = None
        self.active_thread_id = ""
        self.active_thread_title = t("header.untitled_session")
        self.cli_state["session_id"] = None
        self.cli_state["thread_id"] = ""
        self._reset_session_metrics()
        try:
            self.query_one(ConversationLog).clear()
        except Exception:
            pass
        self.remove_class("conversation-mode")
        self.remove_class("running")
        self.remove_class("draft-summary")
        self.add_class("welcome-mode")
        self._first_input = True
        self._refresh_spec_header()
        try:
            self.query_one(StatusBar).update_state(self.cli_state)
        except Exception:
            pass
        self._refresh_side_panel()
        try:
            self.query_one("#subtitle", Static).update(self._welcome_subtitle())
        except Exception:
            pass

        def _focus_welcome() -> None:
            if len(getattr(self, "screen_stack", [])) > 1:
                return
            try:
                if self.has_class("welcome-mode"):
                    self.query_one("#welcome-input", ConversationInput).focus()
            except Exception:
                pass

        self.call_after_refresh(_focus_welcome)

    def _on_session_picked(self, result: Any) -> None:
        if result is None:
            return
        if result == "__deleted_active__":
            self._exit_to_welcome_mode()
            return
        self._enter_conversation_mode()
        self._close_expand_drawer()
        if result == "__new__":
            self._reset_session_metrics()
            self._thread_count += 1
            self.active_thread_id = ""
            self.active_thread_title = f"会话 {self._thread_count}"
            self._gateway_session_id = None
            self.cli_state["session_id"] = None
            self.cli_state["thread_id"] = ""
            self._refresh_spec_header()
            self._create_gateway_session_worker()
            return
        record = result if isinstance(result, dict) else None
        if record is None:
            return
        self._reset_session_metrics()
        self.active_thread_id = str(record.get("thread_id") or "")
        self.active_thread_title = str(
            (record.get("metadata") or {}).get("title") or f"会话 {str(record['session_id'])[:8]}",
        )
        self._gateway_session_id = str(record["session_id"])
        self.cli_state["session_id"] = self._gateway_session_id
        self.cli_state["thread_id"] = self.active_thread_id
        self._refresh_spec_header()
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
            self._refresh_spec_header()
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
            self.cli_state["msg_count"] = len(messages) if isinstance(messages, list) else 0
            self._refresh_side_panel()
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
            self.push_screen(
                MemoryPanel(
                    self._gateway,
                    self._user_id,
                    session_id=self._gateway_session_id,
                )
            )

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
            env_path = Path(__file__).resolve().parents[4] / ".env"

            def _on_settings_closed(saved: bool | None) -> None:
                if saved:
                    self.refresh_locale_ui()
                    self._load_gateway_status()

            self.push_screen(
                SettingsScreen(env_path),
                _on_settings_closed,
            )

    def _focus_conv_input(self) -> None:
        """聚焦对话输入框（切换布局/完成一轮后调用，确保可继续输入）。"""
        if len(getattr(self, "screen_stack", [])) > 1:
            return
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

        if text.lower() in {"/exit", "/quit"}:
            self.exit()
            return

        # 单任务互斥：research 中允许纯文本 Steer，拒绝 / 命令；command 中拒绝一切输入
        if self._active_task_kind == "research" or (
            self.cli_state.get("_running") and self._active_task_kind != "command"
        ):
            if not text.startswith("/"):
                self._queue_steer(text)
                return
            self.query_one(ConversationLog).write(Text(
                "⚠ 当前有研究任务运行中，请等待完成或按 Esc 取消后再执行命令",
                style=theme.ACCENT_WARN,
            ))
            return

        if self._active_task_kind == "command":
            self.query_one(ConversationLog).write(Text(
                "⚠ 当前有命令执行中，请等待完成或按 Esc 取消",
                style=theme.ACCENT_WARN,
            ))
            return

        # 首次输入：从欢迎态切换到对话态
        if self._first_input:
            self._enter_conversation_mode()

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
                self._active_command_worker = self._trigger_report(pending_report)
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

    @staticmethod
    def _is_async_gateway_command(cmd: str) -> bool:
        """判断斜杠命令是否涉及 Gateway 网络调用（必须在异步 worker 中执行）。"""
        parts = cmd.strip().split(maxsplit=1)
        name = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        if name in _LOCAL_SYNC_COMMANDS:
            return False
        if name in {"/tools", "/model", "/report", "/pi"}:
            return True
        if name == "/memory":
            sub = arg.split(maxsplit=1)[0].lower() if arg else ""
            return sub in {"save", "consolidate", "stats", "recall"}
        if name == "/mcp":
            return arg in {"list", "reload"}
        if name == "/skill":
            if not arg or arg == "off":
                return False
            sub_parts = arg.split(maxsplit=1)
            sub = sub_parts[0]
            if sub in _REMOVED_SKILL_SUBS:
                return False
            if sub in {"list", "evolve", "info"}:
                return True
            return " " not in arg
        return False

    def _apply_model_switch_state(self, prov: str | None, mod: str | None) -> None:
        self.provider = prov
        self.model = mod
        self.cli_state["provider"] = prov or ""
        if mod:
            self.cli_state["model"] = mod
        elif prov:
            avail = self.cli_state.get("available_models") or []
            matched = next(
                (m for m in avail if isinstance(m, dict) and m.get("provider") == prov),
                None,
            )
            default_mod = (matched.get("model") if matched else None) or f"{prov}/default"
            self.cli_state["model"] = str(default_mod)
        try:
            self.query_one("#input-info", Static).update(self._input_info())
            self.query_one(StatusBar).update_state(self.cli_state)
        except Exception:
            pass
        self._refresh_spec_header()
        self._refresh_side_panel()

    def _exec_sync_command(self, cmd: str) -> tuple[str, bool]:
        """执行纯同步/线程内 `handle_command`，返回 (缓冲输出, should_exit)。"""
        from io import StringIO
        from rich.console import Console

        buf = StringIO()
        try:
            width = max(80, min(110, self.size.width - 12))
        except Exception:
            width = 100
        temp_console = Console(
            file=buf,
            force_terminal=True,
            color_system="truecolor",
            width=width,
        )
        conv = self.query_one(ConversationLog)

        class _MockRenderer:
            state = conv.state

            def render_markdown(self, md: str) -> None:
                conv.write(Markdown(md))
                conv.write("")

            def _stop_spinner(self) -> None:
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
        return buf.getvalue().rstrip("\r\n"), should_exit

    def _handle_command(self, cmd: str) -> None:
        """处理 / 命令：本地即时命令同步执行，Gateway 命令进异步 worker。"""
        from pathlib import Path

        stripped = cmd.strip()
        parts = stripped.split(maxsplit=1)
        name = parts[0].lower() if parts else ""
        if name == "/clear":
            self.action_clear_screen()
            return
        if name in {"/exit", "/quit"}:
            self.exit()
            return

        if self._is_async_gateway_command(stripped):
            self._active_command_worker = self._run_command_worker(stripped)
            return

        output, should_exit = self._exec_sync_command(stripped)
        conv = self.query_one(ConversationLog)
        if output:
            conv.write(Text.from_ansi(output))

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
            if not pending:
                self.cli_state["subagent_policy"] = "auto"
            self.query_one("#input-info", Static).update(self._input_info())
            self.query_one(StatusBar).update_state(self.cli_state)
            self._refresh_spec_header()
            self._refresh_side_panel()

        # /lang：热刷新界面语言与组件文案
        pending_locale = self.cli_state.get("pending_locale_change")
        if pending_locale is not None:
            self.cli_state["pending_locale_change"] = None
            self.refresh_locale_ui()

        # /subagent <query> / specialist 显式派发
        pending_dispatch = self.cli_state.pop("pending_dispatch", None)
        if isinstance(pending_dispatch, dict) and pending_dispatch.get("query"):
            try:
                asyncio.get_running_loop()
                asyncio.create_task(self._dispatch_research(pending_dispatch))
            except RuntimeError:
                self._research_worker = self._run_research(
                    str(pending_dispatch["query"]),
                    subagent_dispatch=pending_dispatch.get("subagent_dispatch"),
                    specialist_override=pending_dispatch.get("specialist_override"),
                    expert_mode_override=pending_dispatch.get("expert_mode"),
                )

    async def _dispatch_research(self, dispatch: dict[str, Any]) -> None:
        await self._stop_previous_research()
        self._research_worker = self._run_research(
            str(dispatch["query"]),
            subagent_dispatch=dispatch.get("subagent_dispatch"),
            specialist_override=dispatch.get("specialist_override"),
            expert_mode_override=dispatch.get("expert_mode"),
        )

    @work(exclusive=True, group="command")
    async def _run_command_worker(self, cmd: str) -> None:
        """在可取消异步 worker 中执行涉及 Gateway 的斜杠命令，绝不阻塞 UI 事件循环。"""
        parts = cmd.strip().split(maxsplit=1)
        name = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        conv = self.query_one(ConversationLog)

        self._active_task_kind = "command"
        label = "generating report" if name == "/report" else f"running {name}"
        self._start_activity_telemetry(label=label, phase="command")
        dispatched_research = False

        try:
            if name == "/report":
                await self._execute_report(arg)
                return
            if name == "/memory":
                mem_parts = arg.split(maxsplit=1)
                sub = mem_parts[0].lower() if mem_parts else ""
                rest = mem_parts[1].strip() if len(mem_parts) > 1 else ""
                if sub == "save":
                    await self._execute_memory_save_turns(rest)
                    return
                if sub == "consolidate":
                    await self._execute_memory_consolidate()
                    return
            if name == "/mcp" and arg == "reload":
                await self._execute_mcp_reload()
                return
            if name == "/skill" and arg.split(maxsplit=1)[0] == "evolve":
                sub_parts = arg.split(maxsplit=1)
                rest = sub_parts[1].strip() if len(sub_parts) > 1 else ""
                await self._execute_skill_evolve(rest)
                return

            output, should_exit = await asyncio.to_thread(self._exec_sync_command, cmd)
            if output:
                conv.write(Text.from_ansi(output))
            if should_exit:
                self.exit()
                return

            pending_model = self.cli_state.get("pending_model_switch")
            if pending_model is not None:
                self.cli_state["pending_model_switch"] = None
                prov, mod = pending_model
                self._apply_model_switch_state(prov, mod)

            pending_report = self.cli_state.get("pending_report")
            if pending_report is not None:
                self.cli_state["pending_report"] = None
                await self._execute_report(pending_report)

            if self.cli_state.get("pending_mcp_reload"):
                self.cli_state["pending_mcp_reload"] = None
                await self._execute_mcp_reload()

            pending_dispatch = self.cli_state.pop("pending_dispatch", None)
            if isinstance(pending_dispatch, dict) and pending_dispatch.get("query"):
                dispatched_research = True
                await self._dispatch_research(pending_dispatch)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            conv.write(Text(f"✗ Command failed: {exc}", style=theme.ACCENT_WARN))
        finally:
            if self._active_task_kind == "command":
                self._active_task_kind = None
            self._active_command_worker = None
            if not dispatched_research:
                self._stop_activity_telemetry()
            self._focus_conv_input()

    async def _execute_memory_save_turns(self, rest: str) -> None:
        conv = self.query_one(ConversationLog)
        if not rest:
            turns = 1
        else:
            try:
                turns = int(rest)
            except ValueError:
                conv.write(Text(t("usage./memory.save"), style="yellow"))
                return
            if turns < 1:
                conv.write(Text(t("usage./memory.save"), style="yellow"))
                return

        if not self._gateway_session_id:
            conv.write(Text(t("memory.no_session"), style="yellow"))
            return

        try:
            res = await self._get_async_gateway().save_memory_turns(
                self._gateway_session_id,
                turns=turns,
                user_id=self._user_id,
            )
            saved_count = int(res.get("saved_count", 0) or 0)
            turns_scanned = int(res.get("turns_scanned", 0) or 0)
            conv.write(
                Text(
                    t("memory.save_turns_ok", turns=turns_scanned, count=saved_count),
                    style="green",
                )
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            conv.write(
                Text(
                    f"✗ {t('memory.save_turns_failed', err=exc)}",
                    style=theme.ACCENT_WARN,
                )
            )

    async def _execute_memory_consolidate(self) -> None:
        conv = self.query_one(ConversationLog)
        try:
            res = await self._get_async_gateway().consolidate_memory(
                session_id=self._gateway_session_id,
                user_id=self._user_id,
                force=True,
            )
            encoded = int(res.get("encoded_count", 0) or 0)
            consolidated = int(res.get("consolidated", 0) or 0)
            cooled = int(res.get("cooled_count", 0) or 0)
            conv.write(
                Text(
                    t(
                        "memory.consolidate_ok",
                        encoded=encoded,
                        consolidated=consolidated,
                        cooled=cooled,
                    ),
                    style="green",
                )
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            conv.write(
                Text(
                    f"✗ {t('memory.consolidate_failed', err=exc)}",
                    style=theme.ACCENT_WARN,
                )
            )

    async def _execute_mcp_reload(self) -> None:
        conv = self.query_one(ConversationLog)
        try:
            res = await self._get_async_gateway().reload_mcp()
            self._sync_mcp_ui_state(
                servers=res.get("servers"),
                mcp_tool_count=res.get("mcp_tool_count"),
            )
            count = int(res.get("mcp_tool_count", 0) or 0)
            conv.write(Text(f"✓ MCP tools reloaded ({count} MCP tools)", style="green"))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            conv.write(Text(f"✗ MCP reload failed: {exc}", style=theme.ACCENT_WARN))

    async def _execute_skill_evolve(self, rest: str) -> None:
        conv = self.query_one(ConversationLog)
        try:
            client = self._get_async_gateway()
            if not rest:
                res = await client.evolve_skills(mode="cycle")
                records = list(res.get("records") or [])
                if not records:
                    conv.write(Text("Evolution cycle finished: no skills triggered", style="dim"))
                else:
                    conv.write(Text(f"Evolution cycle finished: {len(records)} processed", style="green"))
                    for rec in records:
                        conv.write(Text(
                            f"  {rec['skill_name']} type={rec['evolution_type']} "
                            f"score={float(rec['eval_score']):.2f} decision={rec['gate_decision']}"
                        ))
                return

            new_parts = rest.split(maxsplit=1)
            if new_parts[0] == "new":
                payload = new_parts[1].strip() if len(new_parts) > 1 else ""
                if not payload:
                    conv.write(Text("Usage: /skill evolve new [name] <pattern>", style="yellow"))
                    return
                tokens = payload.split(maxsplit=1)
                if len(tokens) == 2 and re.fullmatch(r"[a-z0-9-]+", tokens[0]):
                    cap_name, pattern = tokens[0], tokens[1].strip()
                else:
                    cap_name, pattern = "", payload
                rec = await client.evolve_skills(
                    mode="capture", skill_name=cap_name or None, pattern=pattern
                )
                if rec.get("accepted"):
                    conv.write(Text(
                        f"Captured '{rec['skill_name']}' "
                        f"score={float(rec['eval_score']):.2f} decision={rec['gate_decision']}",
                        style="green",
                    ))
                else:
                    reason = f" ({rec['reason']})" if rec.get("reason") else ""
                    conv.write(Text(
                        f"Capture rejected for '{rec['skill_name']}' "
                        f"score={float(rec['eval_score']):.2f} decision={rec['gate_decision']}{reason}",
                        style="yellow",
                    ))
                return

            if " " in rest:
                conv.write(Text("Usage: /skill evolve [<name> | new [name] <pattern>]", style="yellow"))
                return

            rec = await client.evolve_skills(mode="skill", skill_name=rest)
            if rec.get("accepted"):
                conv.write(Text(
                    f"Evolved '{rest}' type={rec['evolution_type']} "
                    f"score={float(rec['eval_score']):.2f} decision={rec['gate_decision']}",
                    style="green",
                ))
            else:
                reason = f" ({rec['reason']})" if rec.get("reason") else ""
                conv.write(Text(
                    f"Evolution rejected for '{rest}' "
                    f"type={rec['evolution_type']} score={float(rec['eval_score']):.2f} "
                    f"decision={rec['gate_decision']}{reason}",
                    style="yellow",
                ))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            conv.write(Text(f"✗ Skill evolve failed: {exc}", style=theme.ACCENT_WARN))

    def _handle_report_intent(self, intent: Any, rt: Any) -> bool:
        topic = intent.payload.get("topic", "") if getattr(intent, "payload", None) else ""
        self.cli_state["pending_report"] = topic or ""
        return True

    async def _execute_report(self, pending: str | dict[str, Any]) -> None:
        topic, full = parse_report_arg(pending)
        conv = self.query_one(ConversationLog)
        conv.write(Text(f"Generating report{' on: ' + topic if topic else ''}...", style=theme.ACCENT_BRAND))
        try:
            sid = await self._ensure_gateway_session_async()
            result = await self._get_async_gateway().generate_report(sid, topic=topic or None)
            final_report = str(result.get("final_report") or "")
            self.cli_state["_last_report_markdown"] = final_report
            self.cli_state["_last_report_unexpanded"] = (not full) and bool(final_report)
            try:
                self.query_one("#expand-drawer", ExpandDrawer).refresh_if_open(
                    conv.state,
                    self.cli_state,
                    force=True,
                )
            except Exception:
                pass
            if full:
                if final_report:
                    conv.write(Markdown(final_report))
                    conv.write("")
            else:
                conv.write(build_report_summary_panel(result, topic=topic, final_report=final_report))
                conv.write("")
            artifact_path = result.get("artifact_path")
            where = f" → {artifact_path}" if artifact_path else ""
            conv.write(Text(f"Report generated{where}", style="green"))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            conv.write(Text(f"Report failed: {exc}", style="red"))

    @work(exclusive=True, group="command")
    async def _trigger_report(self, topic: str | dict[str, Any]) -> None:
        self._active_task_kind = "command"
        self._start_activity_telemetry(label="generating report", phase="command")
        try:
            await self._execute_report(topic)
        finally:
            if self._active_task_kind == "command":
                self._active_task_kind = None
            self._active_command_worker = None
            self._stop_activity_telemetry()
            self._focus_conv_input()

    @work(exclusive=True, group="research")
    async def _run_research(
        self,
        question: str,
        *,
        subagent_dispatch: dict[str, Any] | None = None,
        specialist_override: str | None = None,
        expert_mode_override: bool | None = None,
    ) -> None:
        """流式对话/研究——经由 AsyncGatewayClient SSE 消费并渲染。"""
        conv = self.query_one(ConversationLog)
        status = self.query_one(StatusBar)

        conv.render_user_input(question)
        conv.state["round_t0"] = time.monotonic()
        conv.state["model"] = self.cli_state["model"]

        max_r = int(
            self.cli_state.get("max_loop_steps")
            or self.cli_state.get("default_max_loop_steps")
            or 20
        )
        self._active_task_kind = "research"
        self.cli_state["current_round"] = 1
        self.cli_state["max_rounds"] = max_r
        self.cli_state["msg_count"] = int(self.cli_state.get("msg_count", 0) or 0) + 1
        self._refresh_side_panel()
        self._start_activity_telemetry(label=f"Round 1/{max_r} · running", phase="round_start")
        saw_answer = False
        assistant_counted = False

        try:
            sid = await self._ensure_gateway_session_async()
            is_expert = (
                bool(expert_mode_override)
                if expert_mode_override is not None
                else (self.cli_state.get("mode") == "expert")
            )
            endpoint = "research" if is_expert else "chat"
            effective_dispatch = subagent_dispatch
            if effective_dispatch is None and is_expert and not specialist_override:
                policy = self.cli_state.get("subagent_policy", "auto")
                if isinstance(policy, int) and not isinstance(policy, bool):
                    effective_dispatch = {
                        "mode": "count",
                        "count": policy,
                        "explicit": False,
                    }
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
                subagent_dispatch=effective_dispatch,
                specialist_override=specialist_override,
            ):
                if frame.event == "run_started":
                    if frame.data.get("run_id"):
                        self._active_run_id = str(frame.data["run_id"])
                    if frame.data.get("max_loop_steps"):
                        max_r = int(frame.data["max_loop_steps"])
                        cur_r = int(self.cli_state.get("current_round") or 1)
                        self.cli_state["max_rounds"] = max_r
                        self.cli_state["_running_label"] = f"Round {cur_r}/{max_r} · running"
                        status.update_state(self.cli_state)
                        self._update_exec_panel(
                            {"type": "round_start", "round": cur_r, "max_rounds": max_r}
                        )
                    continue
                if frame.event == "buffer_truncated":
                    conv.write(Text(
                        "⚠ 事件流缓冲已裁剪，正在从网关消息与 Run 快照刷新最新状态...",
                        style=theme.ACCENT_WARN,
                    ))
                    try:
                        runs = await client.get_runs(sid)
                        if runs:
                            latest = runs[0]
                            conv.write(Text(
                                f"最新 Run：{latest.get('run_id', '?')} ({latest.get('status', '?')})",
                                style="dim",
                            ))
                        msgs = await client.get_messages(sid)
                        if isinstance(msgs, list):
                            self.cli_state["msg_count"] = len(msgs)
                            self._refresh_side_panel()
                            last_ai = next(
                                (
                                    m
                                    for m in reversed(msgs)
                                    if isinstance(m, dict)
                                    and str(m.get("role", "")).lower() in ("assistant", "ai")
                                    and m.get("content")
                                ),
                                None,
                            )
                            if last_ai is not None:
                                conv.write(Markdown(str(last_ai["content"])))
                    except Exception:
                        pass
                    break
                if frame.event == "cancelled":
                    conv.write(Text("■ Run cancelled by gateway.", style=theme.ACCENT_WARN))
                    break

                event = sse_frame_to_stream_event(frame)
                if event.get("type") == "answer" and event.get("content"):
                    saw_answer = True
                if event.get("type") == "done" and saw_answer and not assistant_counted:
                    assistant_counted = True
                    self.cli_state["msg_count"] = int(self.cli_state.get("msg_count", 0) or 0) + 1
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
                if event.get("type") == "round_start":
                    r = int(event.get("round") or self.cli_state.get("current_round") or 1)
                    m = int(event.get("max_rounds") or self.cli_state.get("max_rounds") or max_r)
                    self.cli_state["current_round"] = r
                    self.cli_state["max_rounds"] = m
                    self.cli_state["_running_label"] = f"Round {r}/{m} · running"
                    status.update_state(self.cli_state)
                    self._update_exec_panel(event)
                if event.get("type") in ("tool_start", "tool_end"):
                    self._update_exec_panel(event)
                etype = event.get("type")
                if etype == "subagent_start":
                    sid_key = str(event.get("subagent_id") or f"sub-{len(self._active_subagents)}")
                    raw_spec = str(event.get("specialist") or "").strip().lower()
                    spec = "pi" if (raw_spec == "pi" or sid_key.startswith("pi-")) else "subagent"
                    prev = self._active_subagents.get(sid_key) or {}
                    self._active_subagents[sid_key] = {
                        "goal": str(event.get("goal") or prev.get("goal") or ""),
                        "tool_name": str(event.get("tool_name") or ""),
                        "step": 0,
                        "status": str(event.get("status") or "running"),
                        "specialist": spec,
                        "parent_subagent_id": event.get("parent_subagent_id") or prev.get("parent_subagent_id"),
                        "started_at": prev.get("started_at") or time.monotonic(),
                    }
                    self._render_subagent_strip()
                    self._render_exec_panel()
                elif etype == "subagent_progress":
                    sid_key = str(event.get("subagent_id") or "")
                    if sid_key:
                        raw_spec = str(event.get("specialist") or "").strip().lower()
                        spec = "pi" if (raw_spec == "pi" or sid_key.startswith("pi-")) else "subagent"
                        entry = self._active_subagents.setdefault(
                            sid_key,
                            {
                                "goal": str(event.get("goal") or ""),
                                "tool_name": "",
                                "step": 0,
                                "status": "running",
                                "specialist": spec,
                                "parent_subagent_id": event.get("parent_subagent_id"),
                                "started_at": time.monotonic(),
                            },
                        )
                        if raw_spec:
                            entry["specialist"] = spec
                        if event.get("goal") and not entry.get("goal"):
                            entry["goal"] = str(event.get("goal"))
                        if event.get("parent_subagent_id") and not entry.get("parent_subagent_id"):
                            entry["parent_subagent_id"] = event.get("parent_subagent_id")
                        if event.get("status") is not None:
                            entry["status"] = str(event.get("status") or "running")
                        if event.get("tool_name") is not None:
                            entry["tool_name"] = str(event.get("tool_name") or "")
                        if event.get("step") is not None:
                            try:
                                entry["step"] = int(event.get("step") or 0)
                            except (TypeError, ValueError):
                                pass
                        self._render_subagent_strip()
                        self._render_exec_panel()
                elif etype == "subagent_end":
                    sid_key = str(event.get("subagent_id") or "")
                    if sid_key:
                        self._active_subagents.pop(sid_key, None)
                        self._render_subagent_strip()
                        self._render_exec_panel()
                conv.render_event(event)
                try:
                    self.query_one("#expand-drawer", ExpandDrawer).refresh_if_open(
                        conv.state,
                        self.cli_state,
                        force=(etype in ("tool_end", "subagent_end", "memory_recall", "done", "error")),
                    )
                except Exception:
                    pass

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
            if self._active_task_kind == "research":
                self._active_task_kind = None
            self._active_run_id = None
            self._stop_activity_telemetry()
            self._refresh_side_panel()
            self._focus_conv_input()

    def _stop_activity_telemetry_timer(self) -> None:
        timer = getattr(self, "_telemetry_timer", None)
        self._telemetry_timer = None
        if timer is not None:
            try:
                timer.stop()
            except Exception:
                pass

    def _start_activity_telemetry(
        self,
        *,
        label: str,
        phase: str = "running",
        tool_name: str = "",
    ) -> None:
        """Start hardware pulse timer, elapsed clock, StatusBar indicator, and #exec-panel."""
        self._stop_activity_telemetry_timer()
        now = time.monotonic()
        self._run_start_time = now
        self._telemetry_tick = 0
        self.cli_state["_running"] = True
        self.cli_state["_running_label"] = label
        self.cli_state["_run_start_time"] = now
        self.cli_state["_telemetry_tick"] = 0
        self._exec_state = {"label": label, "phase": phase, "tool_name": tool_name}
        self.add_class("running")
        try:
            self.query_one(StatusBar).update_state(self.cli_state)
        except Exception:
            pass
        self._render_exec_panel()
        self._render_subagent_strip()
        try:
            self._telemetry_timer = self.set_interval(0.22, self._on_telemetry_tick)
        except Exception:
            self._telemetry_timer = None

    def _stop_activity_telemetry(self) -> None:
        """Stop hardware pulse timer and clear running indicators in StatusBar, #exec-panel & #subagent-strip."""
        self._stop_activity_telemetry_timer()
        self._active_subagents.clear()
        self._exec_state = None
        self._run_start_time = None
        self._telemetry_tick = 0
        self.cli_state["_running"] = False
        self.cli_state["_running_label"] = ""
        self.cli_state["_run_start_time"] = None
        self.cli_state["_telemetry_tick"] = 0
        self.cli_state["current_round"] = 0
        self.cli_state["max_rounds"] = 0
        self.remove_class("running")
        try:
            self.query_one(StatusBar).update_state(self.cli_state)
        except Exception:
            pass
        try:
            self.query_one("#exec-panel", Static).update("")
        except Exception:
            pass
        self._render_subagent_strip()

    def _on_telemetry_tick(self) -> None:
        if not self.is_running or not self.cli_state.get("_running"):
            return
        self._telemetry_tick += 1
        self.cli_state["_telemetry_tick"] = self._telemetry_tick
        try:
            self.query_one(StatusBar).update_state(self.cli_state)
        except Exception:
            pass
        self._render_exec_panel()
        self._render_subagent_strip()

    def _render_subagent_strip(self) -> None:
        """Render compact below-input live status rows for active Subagents and Pi tasks."""
        try:
            strip = self.query_one("#subagent-strip", Static)
        except Exception:
            return
        active = self._active_subagents
        if not active:
            strip.remove_class("visible")
            strip.update("")
            return

        strip.add_class("visible")
        now = time.monotonic()
        max_rows = 5
        items = list(active.items())
        out = Text()
        for idx, (sid_key, info) in enumerate(items[:max_rows]):
            if idx > 0:
                out.append("\n")
            spec = str(info.get("specialist") or "").lower()
            is_pi = spec == "pi" or sid_key.startswith("pi-")
            parent_sid = str(info.get("parent_subagent_id") or "").strip()
            status = str(info.get("status") or "running").lower()
            is_queued = status == "queued"

            if is_queued:
                icon = "◷"
                icon_style = theme.ACCENT_WARN
            else:
                icon = _PULSE_FRAMES[(self._telemetry_tick + idx) % len(_PULSE_FRAMES)]
                icon_style = theme.ACCENT_WARN if is_pi else theme.ACCENT_BRAND

            badge = "↳PI" if (is_pi and parent_sid) else ("PI" if is_pi else "SUB")
            badge_style = theme.ACCENT_WARN if is_pi else theme.ACCENT_BRAND
            id_text = f"{parent_sid}→{sid_key}" if parent_sid else sid_key

            tool_name = str(info.get("tool_name") or "").strip()
            step = int(info.get("step") or 0)
            if is_queued:
                activity = tool_name or "waiting sandbox lock"
            elif tool_name and step > 0:
                activity = f"{tool_name} (step {step})"
            elif tool_name:
                activity = tool_name
            elif step > 0:
                activity = f"step {step}"
            else:
                activity = status or "running"

            started_at = info.get("started_at")
            elapsed_s = max(0.0, now - float(started_at)) if started_at is not None else 0.0
            goal = " ".join(str(info.get("goal") or "").split())
            if len(goal) > 42:
                goal = goal[:39] + "…"

            out.append(f"{icon} ", style=f"bold {icon_style}")
            out.append(badge, style=f"bold {badge_style}")
            out.append(f" {id_text}", style=theme.TEXT_PRIMARY)
            out.append(f" · {activity}", style=theme.ACCENT_WARN if is_queued else theme.TEXT_SECONDARY)
            out.append(f" · {elapsed_s:.0f}s", style=theme.TEXT_DIM)
            if goal:
                out.append(f" · {goal}", style=theme.TEXT_DIM)

        if len(items) > max_rows:
            out.append(f"\n+{len(items) - max_rows} more active", style=theme.TEXT_DIM)
        strip.update(out)

    def _render_exec_panel(self) -> None:
        """Render Industrial Brutalism live telemetry pulse, stopwatch, and Lead status."""
        try:
            panel = self.query_one("#exec-panel", Static)
        except Exception:
            return
        state = self._exec_state
        if state is None and not self.cli_state.get("_running"):
            panel.update("")
            return
        state = state or {
            "label": str(self.cli_state.get("_running_label") or "running"),
            "phase": "running",
            "tool_name": "",
        }
        start_t = (
            self._run_start_time
            if self._run_start_time is not None
            else self.cli_state.get("_run_start_time")
        )
        elapsed = max(0.0, time.monotonic() - float(start_t)) if start_t is not None else 0.0
        mins, secs = divmod(int(elapsed), 60)
        clock = f"{mins:02d}:{secs:02d}"
        pulse = _PULSE_FRAMES[self._telemetry_tick % len(_PULSE_FRAMES)]

        r = int(self.cli_state.get("current_round") or 0)
        m = int(self.cli_state.get("max_rounds") or 0)
        round_prefix = f"Round {r}/{m} · " if m > 0 else ""

        thinking_t0 = None
        try:
            thinking_t0 = self.query_one(ConversationLog).state.get("_thinking_t0")
        except Exception:
            thinking_t0 = None

        out = Text()
        out.append(f"{pulse} ", style=f"bold {theme.ACCENT_BRAND}")
        phase = str(state.get("phase") or "running")
        tool_name = str(state.get("tool_name") or "")

        if thinking_t0 is not None and phase != "command":
            t_sec = max(0.0, time.monotonic() - float(thinking_t0))
            spin = _SPINNER_FRAMES[self._telemetry_tick % len(_SPINNER_FRAMES)]
            if round_prefix:
                out.append(round_prefix, style=theme.TEXT_PRIMARY)
            out.append(f"Thinking {spin} {t_sec:.1f}s", style=theme.ACCENT_THOUGHT)
            out.append(f" · {clock} · Esc cancel", style=theme.TEXT_DIM)
        elif phase == "tool_start" and tool_name:
            out.append(f"{round_prefix}{tool_name}", style=theme.TEXT_PRIMARY)
            out.append(f" · {clock} · Esc cancel", style=theme.TEXT_DIM)
        elif phase == "tool_end" and tool_name:
            out.append(f"✓ {round_prefix}{tool_name}", style=theme.ACCENT_SUCCESS)
            out.append(f" · {clock}", style=theme.TEXT_DIM)
        else:
            label = str(state.get("label") or self.cli_state.get("_running_label") or "running")
            out.append(label, style=theme.TEXT_PRIMARY)
            out.append(f" · {clock} · Esc cancel", style=theme.TEXT_DIM)

        panel.update(out)

    def _update_exec_panel(self, event: Any) -> None:
        """Update execution panel with current activity info."""
        if event is None:
            self._exec_state = None
            try:
                self.query_one("#exec-panel", Static).update("")
            except Exception:
                pass
            return
        if self._run_start_time is None:
            self._run_start_time = time.monotonic()
        r = int(self.cli_state.get("current_round") or 0)
        m = int(self.cli_state.get("max_rounds") or 0)
        etype = event.get("type")
        if etype == "round_start":
            er = int(event.get("round") or r or 1)
            em = int(event.get("max_rounds") or m or 20)
            self._exec_state = {
                "label": f"Round {er}/{em} · thinking…",
                "phase": "round_start",
                "tool_name": "",
            }
            self._render_exec_panel()
            return
        tool_name = str(event.get("tool_name") or "")
        if etype == "tool_start":
            self._exec_state = {
                "label": tool_name,
                "phase": "tool_start",
                "tool_name": tool_name,
            }
            self._render_exec_panel()
        elif etype == "tool_end":
            self._exec_state = {
                "label": tool_name,
                "phase": "tool_end",
                "tool_name": tool_name,
            }
            self._render_exec_panel()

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
