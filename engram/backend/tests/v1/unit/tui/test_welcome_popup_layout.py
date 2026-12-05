"""fix-welcome-popup-width — 欢迎页补全浮层布局回归测试。

背景：浮层宽度规则曾写在 SuggestionPopup.DEFAULT_CSS，Textual 8 作用域
限定到 widget 类使裸 #id 选择器静默失效 → 浮层撑满 InputRow 整行 →
居中块被撑到父容器同宽 → 输入框被顶到左边。规则现位于 EngramTUI.CSS
（App 级），本测试用真实 EngramTUI（App 级 CSS 生效）锁定最终布局：
浮层显示/隐藏前后 #welcome-input 水平位置不变，浮层与输入框同宽对齐。

对应 spec：command-completion ADDED「欢迎页补全浮层不扰动输入框布局」
两个 Scenario（弹出不位移 / 关闭后复原）。
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from engram.backend.app.tui.app import EngramTUI
from engram.backend.app.tui.suggestion_popup import SuggestionPopup


def _fake_runtime() -> SimpleNamespace:
    """最小 runtime：__init__/compose 只读这些属性，其余探测路径均被
    try/except 兜底（模型名解析失败返回 '?'，与本测试无关）。"""
    return SimpleNamespace(
        thread_id="t-test",
        config=SimpleNamespace(runtime=SimpleNamespace(expert_mode=False)),
        capability_registry=SimpleNamespace(get_model=lambda *_: None),
        skill_manager=SimpleNamespace(list_skills=lambda: []),
    )


def test_welcome_popup_keeps_input_centered() -> None:
    """浮层显示/隐藏：#welcome-input 居中位置不变，浮层与输入框同宽对齐。"""

    async def check() -> None:
        app = EngramTUI(_fake_runtime())
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            inp = app.query_one("#welcome-input")
            popup = app.query_one("#welcome-completion", SuggestionPopup)
            assert popup.styles.width is not None, (
                "欢迎页浮层宽度规则未生效（App 级 CSS 缺失？）"
            )
            x_before = inp.region.x

            # Scenario: 浮层弹出不影响输入框位置（浮层与输入框同宽同 x）
            popup.show([("/help", "Show help"), ("/model", "Switch model")])
            await pilot.pause()
            assert inp.region.x == x_before, (
                f"浮层显示扰动输入框位置：{x_before} -> {inp.region.x}"
            )
            assert popup.region.width == inp.region.width
            assert popup.region.x == inp.region.x, "浮层左缘未与输入框对齐"

            # Scenario: 浮层关闭后布局复原
            popup.hide()
            await pilot.pause()
            assert inp.region.x == x_before, (
                f"浮层关闭后输入框位置未复原：{x_before} -> {inp.region.x}"
            )

    asyncio.run(check())
