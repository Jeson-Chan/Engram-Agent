"""SidePanel — 宽屏时右侧会话信息面板（Industrial Brutalism Spec Sheet）。

展示：01 // GATEWAY、02 // CONTEXT、03 // SANDBOX、04 // MCP。
终端足够宽（>= 阈值）时由 App 挂 ``wide`` class 显示，窄屏隐藏。

Industrial Brutalism 视觉词法：
- 分组标题：``01 // GATEWAY``（序号前缀粗体安全橙 ``#F97316`` + 大写白标题 ``#F2F2EE``）
- 分组之间：硬直水平分隔线 ``─``（``theme.BORDER``）
- 进度条：块尺度进度条 ``[████████░░░░░░░░]``（``█`` 填充 + ``░`` 空段；>=80% 转告警红 ``#EF4444``）
- 左侧竖线：手工拼 ``│ `` 细线前缀（``theme.BORDER``）
"""

from __future__ import annotations

from typing import Any

from rich.console import Group
from rich.text import Text
from textual.widgets import Static

from engram.backend.app.i18n import t
from engram.backend.app.tui import theme


def _format_tokens(tokens: int) -> str:
    if tokens >= 1_000_000:
        return f"{tokens / 1_000_000:.1f}M"
    if tokens >= 1_000:
        return f"{tokens / 1_000:.1f}K"
    return str(tokens)


def _bar(fraction: float, width: int = 16, fill_color: str | None = None) -> Text:
    """Industrial block-scale progress bar: ``[████████░░░░░░░░]``."""
    fraction = max(0.0, min(1.0, fraction))
    filled = int(round(fraction * width))
    color = fill_color or (theme.BAR_WARN if fraction >= 0.8 else theme.BAR_FILL)
    bar = Text()
    bar.append("[", style=theme.BORDER)
    if filled:
        bar.append("█" * filled, style=color)
    if width - filled:
        bar.append("░" * (width - filled), style=theme.BAR_EMPTY)
    bar.append("]", style=theme.BORDER)
    return bar


def _divider(width: int = 38) -> Text:
    """分组间硬直分隔线 ``─``。"""
    return Text("─" * width, style=theme.BORDER)


class SidePanel(Static):
    """右侧会话信息面板（Industrial Brutalism）。"""

    DEFAULT_CSS = f"""
    SidePanel {{
        width: 44;
        height: 1fr;
        background: {theme.SURFACE_ALT};
        color: {theme.TEXT_SECONDARY};
        padding: 1 2 1 1;
    }}
    """

    def update_state(self, cli_state: dict[str, Any]) -> None:
        tokens = cli_state.get("current_tokens", 0)
        fraction = cli_state.get("current_fraction", 0.0)
        window = cli_state.get("current_window", 0)
        mcp_count = cli_state.get("mcp_count", 0)
        model = cli_state.get("model", "?")
        mode = cli_state.get("mode", "default")
        sandbox_id = cli_state.get("sandbox_id", "")
        sandbox_configured = bool(cli_state.get("sandbox_configured", False))
        msg_count = int(cli_state.get("msg_count", 0) or 0)
        gateway_state = str(cli_state.get("gateway_state") or "online")
        mcp_servers = cli_state.get("mcp_servers", [])
        pct = fraction * 100.0
        pct_color = theme.BAR_WARN if pct >= 80 else theme.TEXT_PRIMARY

        def header(index: str, title: str) -> Text:
            h = Text()
            h.append(f"{index} // ", style=f"bold {theme.ACCENT_BRAND}")
            h.append(title.upper(), style=f"bold {theme.TEXT_PRIMARY}")
            return h

        def mark_row(
            mark_color: str,
            label: str,
            value: str,
            mark: str = "●",
        ) -> Text:
            row = Text()
            row.append(f"{mark} ", style=mark_color)
            row.append(f"{label}: ", style=theme.TEXT_SECONDARY)
            row.append(value, style=theme.TEXT_PRIMARY)
            return row

        lines: list[Any] = []

        # 01 // GATEWAY
        lines.append(header("01", t("side.gateway")))
        if gateway_state == "online":
            lines.append(mark_row(theme.ACCENT_SUCCESS, t("side.state"), t("side.online"), mark="●"))
        elif gateway_state == "connecting":
            lines.append(mark_row(theme.TEXT_DIM, t("side.state"), t("side.connecting"), mark="○"))
        elif gateway_state == "reconnecting":
            lines.append(
                mark_row(theme.ACCENT_WARN, t("side.state"), t("side.reconnecting"), mark="○")
            )
        elif gateway_state == "auth_error":
            lines.append(mark_row(theme.ACCENT_ERROR, t("side.state"), t("side.auth_error"), mark="✕"))
        else:
            lines.append(mark_row(theme.ACCENT_ERROR, t("side.state"), t("side.offline"), mark="✕"))
        lines.append(_divider())

        # 02 // CONTEXT
        lines.append(header("02", t("side.context")))
        ctx_line = Text()
        ctx_line.append(f"{_format_tokens(tokens)} ", style=f"bold {theme.TEXT_PRIMARY}")
        ctx_line.append(f"({pct:.1f}%)", style=pct_color)
        lines.append(ctx_line)
        lines.append(
            mark_row(
                theme.MARK_WINDOW,
                t("side.context_window"),
                f"{_format_tokens(window)} ({pct:.1f}%)",
                mark="●",
            )
        )
        lines.append(mark_row(theme.MARK_MODEL, t("side.model"), str(model), mark="○"))
        lines.append(mark_row(theme.MARK_MODE, t("side.mode"), str(mode), mark="○"))
        lines.append(mark_row(theme.MARK_MODE, t("side.messages"), str(msg_count), mark="○"))
        lines.append(mark_row(theme.MARK_MCP, t("side.mcp_tools"), str(mcp_count), mark="○"))
        free = max(0.0, 1.0 - fraction) * 100.0
        lines.append(mark_row(theme.MARK_FREE, t("side.free_space"), f"{free:.1f}%", mark="●"))
        bar = _bar(fraction, fill_color=theme.BAR_WARN if pct >= 80 else theme.BAR_FILL)
        bar.append(f"  {pct:.1f}%", style=pct_color)
        lines.append(bar)
        usable = window - tokens if window else 0
        lines.append(
            Text(
                t(
                    "side.usage_summary",
                    used=_format_tokens(tokens),
                    usable=_format_tokens(max(0, usable)),
                ),
                style=theme.TEXT_DIM,
            )
        )
        lines.append(_divider())

        # 03 // SANDBOX
        lines.append(header("03", t("side.sandbox")))
        if sandbox_id:
            lines.append(mark_row(theme.ACCENT_BRAND, t("side.sandbox_id"), sandbox_id, mark="●"))
            lines.append(
                mark_row(theme.ACCENT_SUCCESS, t("side.status"), t("side.status_active"), mark="●")
            )
        elif sandbox_configured:
            lines.append(mark_row(theme.TEXT_DIM, t("side.sandbox_id"), "—", mark="○"))
            lines.append(
                mark_row(theme.TEXT_SECONDARY, t("side.status"), t("side.status_configured"), mark="○")
            )
        else:
            lines.append(mark_row(theme.TEXT_DIM, t("side.sandbox_id"), "—", mark="○"))
            lines.append(
                mark_row(theme.TEXT_DIM, t("side.status"), t("side.status_idle"), mark="○")
            )
        lines.append(_divider())

        # 04 // MCP
        lines.append(header("04", t("side.mcp")))
        if mcp_servers:
            total_tools = sum(s.get("tool_count", 0) for s in mcp_servers)
            for s in mcp_servers:
                healthy = s.get("health_state") == "healthy"
                mark_style = theme.ACCENT_SUCCESS if healthy else theme.ACCENT_ERROR
                status_dot = "●" if healthy else "✕"
                row = Text()
                row.append(f"{status_dot} ", style=mark_style)
                row.append(f"{s['name']}", style=theme.TEXT_PRIMARY)
                row.append(f"  {s['transport']}", style=theme.TEXT_DIM)
                lines.append(row)
            lines.append(
                mark_row(
                    theme.MARK_MCP,
                    t("side.tools"),
                    t("side.tools_loaded", count=total_tools),
                    mark="○",
                )
            )
        else:
            lines.append(
                mark_row(theme.TEXT_DIM, t("side.servers"), t("side.servers_none"), mark="○")
            )
        lines.append(_divider())

        # Version footer
        lines.append(Text("ENGRAM // SYS.V1.0", style=theme.TEXT_DIM))

        prefixed: list[Any] = []
        for line in lines:
            if isinstance(line, Text) and not line.plain:
                prefixed.append(line)
                continue
            bar_line = Text("│ ", style=theme.BORDER)
            bar_line.append_text(line)
            prefixed.append(bar_line)

        self.update(Group(*prefixed))
