"""StatusBar — Industrial Brutalism 底部细状态行 Widget。"""

from __future__ import annotations

import time
from typing import Any

from rich.table import Table
from rich.text import Text
from textual.widget import Widget

from engram.backend.app.i18n import t
from engram.backend.app.tui import theme


def _format_tokens(tokens: int) -> str:
    if tokens >= 1_000_000:
        return f"{tokens / 1_000_000:.1f}M"
    if tokens >= 1_000:
        return f"{tokens / 1_000:.1f}K"
    return str(tokens)


def _format_elapsed(seconds: float) -> str:
    """Format elapsed duration as MM:SS."""
    total = max(0, int(seconds))
    mins, secs = divmod(total, 60)
    return f"{mins:02d}:{secs:02d}"


class StatusBar(Widget):
    """底部细状态行——方括号工业遥测状态、右侧用量与 [/help] 提示。"""

    DEFAULT_CSS = f"""
    StatusBar {{
        height: 1;
        background: transparent;
        color: {theme.TEXT_SECONDARY};
        padding: 0 2;
        margin: 0 2 0 2;
    }}
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._cli_state: dict[str, Any] = {}

    def _on_mount(self, event: Any) -> None:
        self.auto_refresh = None

    def update_state(self, cli_state: dict[str, Any]) -> None:
        """Update status telemetry and repaint immediately."""
        self._cli_state = dict(cli_state)
        self.auto_refresh = None
        self.refresh()

    def render(self) -> Any:
        cli_state = self._cli_state
        tokens = cli_state.get("current_tokens", 0)
        fraction = cli_state.get("current_fraction", 0.0)
        running = bool(cli_state.get("_running", False))
        pct = fraction * 100.0
        pct_color = theme.ACCENT_ERROR if pct >= 80 else theme.TEXT_SECONDARY

        left = Text()
        if running:
            raw_label = str(cli_state.get("_running_label") or "").strip()
            if not raw_label:
                cur_r = int(cli_state.get("current_round") or 0)
                max_r = int(cli_state.get("max_rounds") or 0)
                raw_label = (
                    t("status.round_running", cur=cur_r, max=max_r)
                    if cur_r > 0 and max_r > 0
                    else t("status.running")
                )
            tick = int(cli_state.get("_telemetry_tick") or 0)
            indicator = "[●] " if tick % 2 == 0 else "[○] "
            ind_style = f"bold {theme.ACCENT_BRAND}" if tick % 2 == 0 else theme.ACCENT_ORANGE
            left.append(indicator, style=ind_style)
            left.append(raw_label, style=theme.ACCENT_WARN)
            start_t = cli_state.get("_run_start_time")
            if start_t is not None:
                elapsed = time.monotonic() - float(start_t)
                left.append(f" · {_format_elapsed(elapsed)}", style=theme.TEXT_SECONDARY)
            left.append(f"  [{t('status.esc_interrupt').upper()}]", style=theme.TEXT_DIM)
        else:
            gw_state = str(cli_state.get("gateway_state") or "online")
            if gw_state == "connecting":
                left.append("[CONNECTING]", style=theme.TEXT_DIM)
            elif gw_state == "reconnecting":
                left.append("[RECONNECTING]", style=theme.ACCENT_WARN)
            elif gw_state == "offline":
                left.append("[OFFLINE]", style=theme.ACCENT_ERROR)
            elif gw_state == "auth_error":
                left.append("[AUTH ERR]", style=theme.ACCENT_ERROR)

        right = Text()
        if tokens:
            right.append(f"{_format_tokens(tokens)} ", style=theme.TEXT_SECONDARY)
            right.append(f"({pct:.1f}%)", style=pct_color)
            right.append("   ", style="")
        right.append("[/help]", style=theme.TEXT_DIM)

        grid = Table.grid(expand=True)
        grid.add_column(justify="left", ratio=1)
        grid.add_column(justify="right")
        grid.add_row(left, right)
        return grid
