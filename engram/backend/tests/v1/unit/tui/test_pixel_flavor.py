"""TUI Industrial Brutalism UI 回归测试。

锁两类契约：
1. theme token：Industrial Brutalism 底色系（#0E0F10 / #17191C / #202327）、
   安全橙（#F97316 / #EA580C）、工业白（#F2F2EE）、警戒黄（#EAB308）、零蓝紫青
2. side_panel Spec Sheet 词法：01 // ~ 04 // 编号大写标题、─ 硬直分隔线、
   ● / ○ / ✕ 语义状态点、块尺度进度条 [████████░░░░░░░░] + ≥80% BAR_WARN 红
"""

from __future__ import annotations

import pytest
from rich.console import Console
from rich.text import Text

from engram.backend.app.cli import banner
from engram.backend.app.i18n import get_locale, set_locale
from engram.backend.app.tui import theme
from engram.backend.app.tui.side_panel import SidePanel, _bar, _divider


@pytest.fixture(autouse=True)
def _restore_locale():
    orig = get_locale()
    yield
    set_locale(orig)


def _render(t: Text) -> str:
    return t.plain


# ── theme token 契约 ─────────────────────────────────────────


def test_theme_bg_aligns_with_brutalist_palette() -> None:
    assert theme.BG == "#0E0F10"
    assert theme.SURFACE == "#17191C"
    assert theme.SURFACE_ALT == "#202327"
    assert theme.SURFACE_ELEVATED == "#282C32"
    assert theme.BORDER == "#3A3F47"
    assert theme.BORDER_SUBTLE == "#2A2E33"


def test_theme_brutalist_accents_zero_aurora() -> None:
    assert theme.ACCENT_ORANGE == "#EA580C"
    assert theme.ACCENT_USER == "#EA580C"
    assert theme.BORDER_FOCUS == "#F97316"
    assert theme.BAR_FILL == "#F97316"
    assert theme.BAR_WARN == "#EF4444"
    assert theme.ACCENT_BRAND == "#F97316"
    assert theme.ACCENT_ASSISTANT == "#F2F2EE"
    assert theme.ACCENT_THOUGHT == "#EAB308"
    assert theme.ACCENT_SUCCESS == "#22C55E"
    assert theme.ACCENT_ERROR == "#EF4444"
    assert theme.TOOL_BLUE == "#9CA3AF"
    assert not hasattr(theme, "AURORA_STOPS")
    assert not hasattr(theme, "aurora_color")
    assert not hasattr(theme, "aurora_text")
    assert not hasattr(theme, "is_reduced_motion")


def test_banner_colors_brutalist() -> None:
    assert banner._LETTER_COLOR == "#F2F2EE"
    assert banner._SHADOW_COLOR == "#3A3F47"
    assert not hasattr(banner, "_ACCENT_COLOR")


# ── side_panel Brutalist Spec Sheet 词法 ──────────────────────


def test_divider_is_hard_hairline() -> None:
    line = _divider(10)
    assert _render(line) == "─" * 10


def test_bar_block_scale_and_threshold_color() -> None:
    """块尺度进度条：[████████░░░░░░░░]；≥80% 转 BAR_WARN 告警红。"""
    bar = _bar(0.4, width=10)
    assert _render(bar) == "[" + "█" * 4 + "░" * 6 + "]"
    span_colors = [str(s.style) for s in bar.spans]
    assert theme.BAR_FILL in span_colors
    assert theme.BAR_EMPTY in span_colors

    warn_bar = _bar(0.85, width=10)
    warn_colors = [str(s.style) for s in warn_bar.spans]
    assert theme.BAR_WARN in warn_colors


def test_sidepanel_renders_brutalist_lexicon_and_i18n() -> None:
    set_locale("zh")
    panel = SidePanel()
    state = {
        "current_tokens": 40_000,
        "current_fraction": 0.4,
        "current_window": 100_000,
        "mcp_count": 3,
        "model": "deepseek-chat",
        "mode": "default",
        "sandbox_id": "sbx-1",
        "mcp_servers": [
            {"name": "ctx7", "transport": "http", "tool_count": 2, "health_state": "healthy"},
        ],
    }
    panel.update_state(state)
    console = Console(width=100, record=True)
    console.print(panel._Static__content)
    out = console.export_text()
    assert "01 // " in out
    assert "02 // " in out
    assert "03 // " in out
    assert "04 // " in out
    assert "──" in out
    assert "● " in out
    assert "○ " in out
    assert "[" in out and "█" in out and "░" in out
    assert "│ " in out
    assert "sbx-1" in out
    assert "网关" in out

    set_locale("en")
    panel.update_state(state)
    console_en = Console(width=100, record=True)
    console_en.print(panel._Static__content)
    out_en = console_en.export_text()
    assert "01 // GATEWAY" in out_en
    assert "02 // CONTEXT" in out_en
    assert "03 // SANDBOX" in out_en
    assert "04 // MCP" in out_en


def test_mcp_health_uses_status_dots() -> None:
    """MCP 健康度状态点：healthy=● / unhealthy=✕。"""
    panel = SidePanel()
    state = {
        "current_tokens": 0,
        "current_fraction": 0.0,
        "current_window": 0,
        "mcp_count": 1,
        "model": "m",
        "mode": "default",
        "sandbox_id": "",
        "mcp_servers": [
            {"name": "s1", "transport": "http", "tool_count": 1, "health_state": "unhealthy"},
        ],
    }
    panel.update_state(state)
    console = Console(width=100, record=True)
    console.print(panel._Static__content)
    out = console.export_text()
    assert "✕ s1" in out
