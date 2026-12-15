"""Banner 测试 — Industrial Stencil 纯字符字标 + #F2F2EE/#3A3F47 + 6 行布局 + 紧凑模式。"""

from __future__ import annotations

from engram.backend.app.cli.banner import (
    _COMPACT_ENGRAM,
    _LETTER_COLOR,
    _PIXEL_ENGRAM,
    _SHADOW_COLOR,
    render_logo,
)


def test_banner_uses_industrial_brutalist_colors() -> None:
    """Industrial Stencil 仅使用白/钢灰，零蓝紫青。"""
    assert _LETTER_COLOR == "#F2F2EE"
    assert _SHADOW_COLOR == "#3A3F47"


def test_render_logo_rows_and_compact_fallback() -> None:
    """render_logo 为 6 行布局，compact 模式适配 <78 列窄终端。"""
    logo = render_logo()
    assert len(_PIXEL_ENGRAM) == 6
    assert logo.plain.count("\n") == 5
    assert "█" in logo.plain
    assert "░" in logo.plain
    assert max(len(line) for line in logo.plain.splitlines()) > 55

    compact = render_logo(compact=True)
    assert len(_COMPACT_ENGRAM) == 6
    assert compact.plain.count("\n") == 5
    assert max(len(line) for line in compact.plain.splitlines()) < 50
