"""ExpandDrawer — Non-blocking toggleable Ctrl+E detail drawer (Report / Thought / Tools)."""

from __future__ import annotations

import time
from typing import Any, Literal

from rich.markdown import Markdown
from rich.panel import Panel
from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Container, Horizontal
from textual.widgets import Button, RichLog, Static

from engram.backend.app.i18n import t
from engram.backend.app.tui import theme

TabName = Literal["report", "thought", "tools", "memory"]

_THROTTLE_SECONDS = 0.15


class _DrawerTabButton(Button):
    """Non-focusable tab button so switching tabs does not steal chat input focus."""

    can_focus = False


class _DrawerLog(RichLog):
    """Focusable scrollable body inside ExpandDrawer."""

    can_focus = True


class ExpandDrawer(Container):
    """Toggleable bottom drawer inside #main-col for Report, Thought, and Tool outputs."""

    DEFAULT_CSS = f"""
    ExpandDrawer {{
        display: none;
        height: 45%;
        min-height: 10;
        max-height: 60%;
        border-top: heavy {theme.ACCENT_BRAND};
        background: {theme.SURFACE};
        padding: 0 1;
    }}
    ExpandDrawer.open {{
        display: block;
    }}
    ExpandDrawer #expand-drawer-header {{
        height: 1;
        width: 100%;
        background: {theme.SURFACE_ALT};
        padding: 0 1;
        layout: horizontal;
        align-vertical: middle;
        overflow-x: hidden;
        overflow-y: hidden;
    }}
    ExpandDrawer Button.drawer-tab {{
        height: 1;
        min-width: 1;
        width: auto;
        border: none;
        background: {theme.SURFACE_ALT};
        color: {theme.TEXT_SECONDARY};
        padding: 0 1;
        margin: 0 1 0 0;
    }}
    ExpandDrawer Button.drawer-tab:hover {{
        background: {theme.SURFACE_ELEVATED};
        color: {theme.TEXT_PRIMARY};
        border: none;
    }}
    ExpandDrawer Button.drawer-tab:focus {{
        border: none;
    }}
    ExpandDrawer Button.drawer-tab.-active {{
        background: {theme.ACCENT_BRAND};
        color: {theme.BG};
        text-style: bold;
        border: none;
    }}
    ExpandDrawer Button.drawer-tab.-active:hover {{
        background: {theme.ACCENT_ORANGE};
        color: {theme.BG};
        border: none;
    }}
    ExpandDrawer #expand-drawer-hint {{
        width: 1fr;
        height: 1;
        content-align: right middle;
        color: {theme.TEXT_DIM};
        overflow: hidden;
        text-wrap: nowrap;
    }}
    ExpandDrawer #expand-drawer-log {{
        height: 1fr;
        background: {theme.SURFACE};
        border: none;
        padding: 0 1;
    }}
    ExpandDrawer #expand-drawer-log:focus {{
        border: none;
        background: {theme.SURFACE};
    }}
    """

    def __init__(self, *, id: str = "expand-drawer") -> None:
        super().__init__(id=id)
        self.active_tab: TabName = "tools"
        self._conv_state: dict[str, Any] = {}
        self._cli_state: dict[str, Any] = {}
        self._last_render_ts: float = 0.0

    @property
    def is_open(self) -> bool:
        return self.has_class("open")

    def compose(self) -> ComposeResult:
        with Horizontal(id="expand-drawer-header"):
            yield _DrawerTabButton(
                t("drawer.tab_report"),
                id="tab-report",
                classes="drawer-tab",
                compact=True,
            )
            yield _DrawerTabButton(
                t("drawer.tab_thought"),
                id="tab-thought",
                classes="drawer-tab",
                compact=True,
            )
            yield _DrawerTabButton(
                t("drawer.tab_tools"),
                id="tab-tools",
                classes="drawer-tab",
                compact=True,
            )
            yield _DrawerTabButton(
                t("drawer.tab_memory"),
                id="tab-memory",
                classes="drawer-tab",
                compact=True,
            )
            yield Static(t("drawer.hint"), id="expand-drawer-hint")
        yield _DrawerLog(id="expand-drawer-log", markup=True, auto_scroll=False)

    def on_mount(self) -> None:
        self._update_tabs()

    def open_smart(self, conv_state: dict[str, Any], cli_state: dict[str, Any]) -> None:
        """Open drawer and auto-select the most relevant tab."""
        self._conv_state = conv_state
        self._cli_state = cli_state

        if cli_state.get("_last_report_unexpanded") and cli_state.get("_last_report_markdown"):
            self.active_tab = "report"
            cli_state["_last_report_unexpanded"] = False
        elif conv_state.get("tool_results"):
            self.active_tab = "tools"
        elif conv_state.get("thinking_log") or conv_state.get("_thinking_buffer"):
            self.active_tab = "thought"
        elif conv_state.get("recalled_memories"):
            self.active_tab = "memory"
        elif cli_state.get("_last_report_markdown"):
            self.active_tab = "report"
        else:
            self.active_tab = "tools"

        self.add_class("open")
        self._update_tabs()
        self._render_active_tab(force=True)

    def close(self) -> None:
        """Collapse the drawer."""
        self.remove_class("open")

    def toggle(self, conv_state: dict[str, Any], cli_state: dict[str, Any]) -> bool:
        """Toggle drawer visibility; returns True if opened, False if closed."""
        if self.is_open:
            self.close()
            return False
        self.open_smart(conv_state, cli_state)
        return True

    def select_tab(
        self,
        tab: TabName,
        conv_state: dict[str, Any] | None = None,
        cli_state: dict[str, Any] | None = None,
    ) -> None:
        """Switch active tab and render immediately."""
        if conv_state is not None:
            self._conv_state = conv_state
        if cli_state is not None:
            self._cli_state = cli_state
        self.active_tab = tab
        if tab == "report" and self._cli_state.get("_last_report_markdown"):
            self._cli_state["_last_report_unexpanded"] = False
        self._update_tabs()
        self._render_active_tab(force=True)

    def refresh_if_open(
        self,
        conv_state: dict[str, Any],
        cli_state: dict[str, Any],
        *,
        force: bool = False,
    ) -> None:
        """Refresh tab badges and active tab body if the drawer is currently open."""
        self._conv_state = conv_state
        self._cli_state = cli_state
        if not self.is_open:
            return
        self._update_tabs()
        self._render_active_tab(force=force)

    def refresh_locale(self) -> None:
        """Refresh localized tab labels, hint, and empty-state content."""
        if not self.is_mounted:
            return
        self._update_tabs()
        if self.is_open:
            self._render_active_tab(force=True)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        tab_map: dict[str, TabName] = {
            "tab-report": "report",
            "tab-thought": "thought",
            "tab-tools": "tools",
            "tab-memory": "memory",
        }
        tab = tab_map.get(event.button.id or "")
        if tab is not None:
            self.select_tab(tab)
            event.stop()

    def _update_tabs(self) -> None:
        if not self.is_mounted:
            return
        has_report = bool(self._cli_state.get("_last_report_markdown"))
        unread_report = bool(self._cli_state.get("_last_report_unexpanded")) and has_report
        report_label = t("drawer.tab_report")
        if unread_report:
            report_label = f"{report_label} ●"
        elif has_report:
            report_label = f"{report_label} (1)"

        thinking_log = self._conv_state.get("thinking_log") or []
        thinking_live = bool(self._conv_state.get("_thinking_buffer"))
        thought_count = len(thinking_log)
        thought_base = t("drawer.tab_thought")
        if thinking_live and thought_count:
            thought_label = f"{thought_base} ({thought_count}) LIVE"
        elif thinking_live:
            thought_label = f"{thought_base} LIVE"
        elif thought_count:
            thought_label = f"{thought_base} ({thought_count})"
        else:
            thought_label = thought_base

        tool_results = self._conv_state.get("tool_results") or []
        tool_count = len(tool_results)
        tools_base = t("drawer.tab_tools")
        tools_label = f"{tools_base} ({tool_count})" if tool_count else tools_base

        recalled = self._conv_state.get("recalled_memories") or []
        memory_count = len(recalled)
        memory_base = t("drawer.tab_memory")
        memory_label = f"{memory_base} ({memory_count})" if memory_count else memory_base

        specs: tuple[tuple[TabName, str, str], ...] = (
            ("report", "#tab-report", report_label),
            ("thought", "#tab-thought", thought_label),
            ("tools", "#tab-tools", tools_label),
            ("memory", "#tab-memory", memory_label),
        )
        for name, selector, label in specs:
            try:
                btn = self.query_one(selector, Button)
                btn.label = label
                if self.active_tab == name:
                    btn.add_class("-active")
                else:
                    btn.remove_class("-active")
            except Exception:
                pass

        try:
            self.query_one("#expand-drawer-hint", Static).update(t("drawer.hint"))
        except Exception:
            pass

    def _render_active_tab(self, *, force: bool = False) -> None:
        if not self.is_mounted:
            return
        now = time.monotonic()
        if not force and (now - self._last_render_ts) < _THROTTLE_SECONDS:
            return
        self._last_render_ts = now

        try:
            log = self.query_one("#expand-drawer-log", RichLog)
        except Exception:
            return
        log.clear()

        if self.active_tab == "report":
            md = self._cli_state.get("_last_report_markdown")
            if md:
                log.write(Markdown(str(md), style=theme.TEXT_PRIMARY))
            else:
                log.write(Text(t("drawer.empty_report"), style=theme.TEXT_DIM))
            return

        if self.active_tab == "thought":
            thinking_log = self._conv_state.get("thinking_log") or []
            live_buf = str(self._conv_state.get("_thinking_buffer") or "")
            if not thinking_log and not live_buf:
                log.write(Text(t("drawer.empty_thought"), style=theme.TEXT_DIM))
                return
            for entry in thinking_log:
                ms = entry.get("ms", 0)
                text = str(entry.get("text", ""))
                log.write(
                    Panel(
                        Text(text, style=theme.TEXT_SECONDARY),
                        title=Text(f"{t('conv.thought')} ({ms}ms)", style=theme.ACCENT_THOUGHT),
                        border_style=theme.BORDER,
                    )
                )
            if live_buf:
                log.write(
                    Panel(
                        Text(live_buf, style=theme.TEXT_SECONDARY),
                        title=Text(f"{t('conv.thought')} (LIVE)", style=theme.ACCENT_BRAND),
                        border_style=theme.ACCENT_BRAND,
                    )
                )
            return

        if self.active_tab == "memory":
            recalled = self._conv_state.get("recalled_memories") or []
            if not recalled:
                log.write(Text(t("drawer.empty_memory"), style=theme.TEXT_DIM))
                return
            type_colors = {
                "episodic": theme.MEM_TYPE_EPISODIC,
                "semantic": theme.MEM_TYPE_SEMANTIC,
                "procedural": theme.MEM_TYPE_PROCEDURAL,
            }
            for item in recalled:
                mtype = str(item.get("type", "episodic"))
                t_color = type_colors.get(mtype, theme.ACCENT_BRAND)
                score = float(item.get("score", 0.0) or 0.0)
                similarity = float(item.get("similarity", 0.0) or 0.0)
                strength = float(item.get("strength", 0.0) or 0.0)
                title = Text()
                title.append(f"[{mtype}]", style=f"bold {t_color}")
                title.append(
                    f" score={score:.2f} · sim={similarity:.2f} · str={strength:.2f}",
                    style=theme.ACCENT_SUCCESS if strength >= 0.65 else theme.ACCENT_WARN,
                )
                log.write(
                    Panel(
                        Text(str(item.get("content", "")), style=theme.TEXT_PRIMARY),
                        title=title,
                        subtitle=Text(str(item.get("id", ""))[:12], style=theme.TEXT_DIM),
                        border_style=theme.BORDER,
                    )
                )
            return

        results = self._conv_state.get("tool_results") or []
        if not results:
            log.write(Text(t("drawer.empty_tools"), style=theme.TEXT_DIM))
            return
        for item in results:
            log.write(
                Panel(
                    Text(str(item.get("result", "")), style=theme.TEXT_SECONDARY),
                    title=Text(str(item.get("tool", "")), style=theme.ACCENT_BRAND),
                    border_style=theme.BORDER,
                )
            )
