"""Banner 测试 — Industrial Stencil 纯字符字标 + #F2F2EE/#3A3F47/#EA580C + 6 行布局 + 紧凑模式 + 双语铭牌。"""

from __future__ import annotations

import pytest

from engram.backend.app.cli.banner import (
    _ACCENT_COLOR,
    _COMPACT_ENGRAM,
    _LETTER_COLOR,
    _PIXEL_ENGRAM,
    _SHADOW_COLOR,
    render_banner,
    render_logo,
)
from engram.backend.app.i18n import get_locale, set_locale


@pytest.fixture(autouse=True)
def _restore_locale():
    orig = get_locale()
    yield
    set_locale(orig)


def test_banner_uses_stencil_wordmark_and_localized_nameplate() -> None:
    set_locale("en")
    banner_en = render_banner("ENGRAM")
    text_en = str(banner_en)
    assert "████████░" in text_en
    assert "ENGRAM // SYS.V1.0" in text_en
    assert "Long-term memory research agent" in text_en
    assert "♦" not in text_en
    assert "★" not in text_en

    set_locale("zh")
    banner_zh = render_banner("ENGRAM")
    assert "ENGRAM // SYS.V1.0" in str(banner_zh)
    assert "长时记忆研究智能体" in str(banner_zh)


def test_banner_uses_industrial_brutalist_colors() -> None:
    """Industrial Stencil 仅使用白/钢灰/安全橙，零蓝紫青。"""
    assert _LETTER_COLOR == "#F2F2EE"
    assert _SHADOW_COLOR == "#3A3F47"
    assert _ACCENT_COLOR == "#EA580C"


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
