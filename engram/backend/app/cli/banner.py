"""Engram banner — Industrial Stencil pure-char wordmark for TUI welcome page."""

from __future__ import annotations

from rich.text import Text

_LETTER_COLOR = "#F2F2EE"
_SHADOW_COLOR = "#3A3F47"

# 6-row heavy block stencil wordmark (E N G R A M) with Neubrutalist hard offset shadow ░
_PIXEL_ENGRAM = [
    "████████░  ███░    ██░  ████████░  ███████░    ██████░   ███░   ███░",
    "██░░░░░░░  ████░   ██░  ██░░░░░░░  ██░   ██░  ██░   ██░  ████░ ████░",
    "██████░░░  ██░██░  ██░  ██░  ████░ ███████░   ████████░  ██░████░██░",
    "██░░░░░░░  ██░ ██░ ██░  ██░    ██░ ██░  ██░   ██░   ██░  ██░ ░░░ ██░",
    "████████░  ██░  █████░  ████████░  ██░   ██░  ██░   ██░  ██░     ██░",
    " ░░░░░░░░   ░░░  ░░░░░   ░░░░░░░░   ░░    ░░   ░░    ░░   ░░      ░░",
]

# Compact variant for narrow terminals (< 78 columns)
_COMPACT_ENGRAM = [
    "████░ ██░ █░ █████░ ████░░  ███░  ██░  ██░",
    "█░░░░ ███░█░ █░░░░░ █░  █░ █░  █░ ███░███░",
    "███░░ █░███░ █░ ██░ ████░░ █████░ █░███░█░",
    "█░░░░ █░ ██░ █░  █░ █░ █░  █░  █░ █░ ░  █░",
    "████░ █░  █░ █████░ █░  █░ █░  █░ █░    █░",
    " ░░░░  ░   ░  ░░░░░  ░   ░  ░   ░  ░     ░",
]


def _append_stencil_row(target: Text, row: str) -> None:
    """Append a stencil row styling solid block glyphs vs offset shadow."""
    idx = 0
    n = len(row)
    while idx < n:
        ch = row[idx]
        if ch == "█":
            end = idx + 1
            while end < n and row[end] == "█":
                end += 1
            target.append(row[idx:end], style=_LETTER_COLOR)
            idx = end
        elif ch == "░":
            end = idx + 1
            while end < n and row[end] == "░":
                end += 1
            target.append(row[idx:end], style=_SHADOW_COLOR)
            idx = end
        else:
            end = idx + 1
            while end < n and row[end] not in ("█", "░"):
                end += 1
            target.append(row[idx:end])
            idx = end


def render_logo(*, compact: bool = False) -> Text:
    """Return the pure-Unicode stencil ENGRAM wordmark for TUI centering."""
    rows = _COMPACT_ENGRAM if compact else _PIXEL_ENGRAM
    result = Text(justify="center")
    for idx, row in enumerate(rows):
        _append_stencil_row(result, row)
        if idx < len(rows) - 1:
            result.append("\n")
    return result
