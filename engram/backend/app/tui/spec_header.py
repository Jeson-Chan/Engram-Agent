"""SpecHeader — Industrial Brutalism 2-row conversation telemetry header."""

from __future__ import annotations

from typing import Any

from rich.table import Table
from rich.text import Text
from textual.widget import Widget

from engram.backend.app.i18n import get_locale, t
from engram.backend.app.tui import theme


class SpecHeader(Widget):
    """Sharp-edged 2-row conversation header with session title and telemetry pills."""

    DEFAULT_CSS = f"""
    SpecHeader {{
        height: 2;
        background: {theme.SURFACE};
        border-bottom: solid {theme.BORDER};
        color: {theme.TEXT_SECONDARY};
        padding: 0 2;
        margin: 0;
    }}
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._cli_state: dict[str, Any] = {}
        self._thread_title: str = ""

    def update_state(self, cli_state: dict[str, Any], thread_title: str = "") -> None:
        """Update header state and refresh display."""
        self._cli_state = dict(cli_state)
        if thread_title:
            self._thread_title = thread_title
        elif not self._thread_title:
            self._thread_title = str(cli_state.get("session_title") or "")
        self.refresh()

    def render(self) -> Table:
        gw_state = str(self._cli_state.get("gateway_state") or "online")
        mode = str(self._cli_state.get("mode") or "default").lower()
        title = self._thread_title.strip() or t("header.untitled_session")

        left = Text(title, style=f"bold {theme.TEXT_PRIMARY}")

        gw_map = {
            "online": ("[ONLINE]", theme.ACCENT_SUCCESS),
            "connecting": ("[CONNECTING]", theme.TEXT_DIM),
            "reconnecting": ("[RECONNECTING]", theme.ACCENT_WARN),
            "offline": ("[OFFLINE]", theme.ACCENT_ERROR),
            "auth_error": ("[AUTH ERR]", theme.ACCENT_ERROR),
        }
        gw_pill, gw_style = gw_map.get(gw_state, ("[ONLINE]", theme.ACCENT_SUCCESS))
        mode_pill = f"[{mode.upper()}]"
        mode_style = theme.ACCENT_BRAND if mode == "expert" else theme.TEXT_SECONDARY
        locale_pill = f"[{get_locale().upper()}]"
        shortcuts_pill = f"[{t('header.shortcuts')}]"

        right = Text()
        right.append(gw_pill, style=gw_style)
        right.append(" ", style="")
        right.append(mode_pill, style=mode_style)
        right.append(" ", style="")
        right.append(locale_pill, style=theme.TEXT_PRIMARY)
        right.append(" ", style="")
        right.append(shortcuts_pill, style=theme.TEXT_DIM)

        grid = Table.grid(expand=True)
        grid.add_column(justify="left", ratio=1)
        grid.add_column(justify="right")
        grid.add_row(left, right)
        return grid
