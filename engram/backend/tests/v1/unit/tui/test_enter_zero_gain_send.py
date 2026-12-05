"""fix-enter-completion-blocking — Enter 零增益放行回归测试。

背景：浮层可见时 Enter 一律被补全消费，输入已是完整命令时（选中项 ==
当前词）补全零增益——第一次 Enter 只加尾随空格、消息不发送。修复：
①零增益时 Enter 放行为发送；②唯一候选 == 当前词时浮层自动收起；
③真补全（选中项 != 当前词）Enter 仍补全、不发送。

对应 spec：command-completion MODIFIED「TUI 命令名补全」——
Scenario「完整命令直接发送」「前缀补全行为保留」。

用真实 EngramTUI 宿主（fix-welcome-popup-width 已实证最小宿主测不出
App 级 CSS/焦点链路问题）。
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from engram.backend.app.tui.app import EngramTUI
from engram.backend.app.tui.suggestion_popup import SuggestionPopup


def _fake_runtime() -> SimpleNamespace:
    """最小 runtime：__init__/compose 只读这些属性，其余探测路径均被
    try/except 兜底（test_welcome_popup_layout.py 同款）。"""
    return SimpleNamespace(
        thread_id="t-test",
        config=SimpleNamespace(
            runtime=SimpleNamespace(expert_mode=False, max_loop_steps=4),
        ),
        capability_registry=SimpleNamespace(get_model=lambda *_: None),
        skill_manager=SimpleNamespace(list_skills=lambda: []),
    )


def test_full_command_enter_sends_first_press() -> None:
    """完整命令（选中项 == 当前词，零增益）：单次 Enter 即发送。"""

    async def check() -> None:
        app = EngramTUI(_fake_runtime())
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            inp = app.query_one("#welcome-input")
            popup = app.query_one("#welcome-completion", SuggestionPopup)
            inp.focus()
            for ch in "/hel":
                await pilot.press(ch)
            await pilot.pause()
            # 前缀阶段：浮层确实展示（否则下面的"收起"断言测不到任何东西）
            assert popup.visible, "前缀阶段浮层应展示"
            assert popup.selected == "/help"
            await pilot.press("p")
            await pilot.pause()
            # 零增益：浮层自动收起（唯一候选 == 当前词）
            assert not popup.visible, "零增益状态浮层应自动收起"
            # 单次 Enter 即发送：输入清空 + 离开欢迎态
            await pilot.press("enter")
            await pilot.pause()
            assert inp.text == "", f"第一次 Enter 应发送（text={inp.text!r}）"
            assert app._first_input is False, "第一次 Enter 应真正发出消息"

    asyncio.run(check())


def test_paste_complete_command_auto_collapses() -> None:
    """粘贴完整命令（浮层此前为空）：新候选仍要判零增益、自动收起。"""

    async def check() -> None:
        app = EngramTUI(_fake_runtime())
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            inp = app.query_one("#welcome-input")
            popup = app.query_one("#welcome-completion", SuggestionPopup)
            inp.focus()
            inp.insert("/help")
            await pilot.pause()
            assert not popup.visible, "粘贴完整命令后浮层不应显示零增益列表"
            await pilot.press("enter")
            await pilot.pause()
            assert inp.text == "", f"单次 Enter 应发送（text={inp.text!r}）"
            assert app._first_input is False

    asyncio.run(check())


def test_backspace_to_complete_command_auto_collapses() -> None:
    """退格到完整命令：候选由无到有，也要判零增益并收起。"""

    async def check() -> None:
        app = EngramTUI(_fake_runtime())
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            inp = app.query_one("#welcome-input")
            popup = app.query_one("#welcome-completion", SuggestionPopup)
            inp.focus()
            for ch in "/helpx":
                await pilot.press(ch)
            await pilot.pause()
            assert not popup.visible  # 无候选
            await pilot.press("backspace")
            await pilot.pause()
            assert not popup.visible, "退格到 /help 后不应显示零增益列表"
            await pilot.press("enter")
            await pilot.pause()
            assert inp.text == "", f"单次 Enter 应发送（text={inp.text!r}）"
            assert app._first_input is False

    asyncio.run(check())


def test_uppercase_complete_command_sends_first_press() -> None:
    """/HELP：零增益比较大小写不敏感（命令派发本身不区分大小写）。"""

    async def check() -> None:
        app = EngramTUI(_fake_runtime())
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            inp = app.query_one("#welcome-input")
            popup = app.query_one("#welcome-completion", SuggestionPopup)
            inp.focus()
            for ch in "/HELP":
                await pilot.press(ch)
            await pilot.pause()
            assert not popup.visible
            await pilot.press("enter")
            await pilot.pause()
            assert inp.text == "", f"单次 Enter 应发送（text={inp.text!r}）"
            assert app._first_input is False

    asyncio.run(check())


def test_hint_candidate_not_inserted_and_enter_sends() -> None:
    """/rounds 参数位：<n> 是纯提示候选，Enter 发送而不是把 <n> 写进去。"""

    async def check() -> None:
        app = EngramTUI(_fake_runtime())
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            inp = app.query_one("#welcome-input")
            popup = app.query_one("#welcome-completion", SuggestionPopup)
            inp.focus()
            for ch in "/rounds 5":
                await pilot.press(ch)
            await pilot.pause()
            assert popup.visible, "参数位应显示取值提示"
            assert popup.selected is None, "纯提示候选不应默认选中"
            assert popup.selected_insertable is False
            await pilot.press("enter")
            await pilot.pause()
            assert inp.text == "", f"Enter 应发送 /rounds 5 而非补全（text={inp.text!r}）"
            assert app._first_input is False
            assert app.cli_state.get("max_loop_steps") == 5

    asyncio.run(check())


def test_tab_completes_after_zero_gain_collapse() -> None:
    """Tab 的补全语义不随浮层自动收起而丢失（D3）：补上尾随空格。"""

    async def check() -> None:
        app = EngramTUI(_fake_runtime())
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            inp = app.query_one("#welcome-input")
            popup = app.query_one("#welcome-completion", SuggestionPopup)
            inp.focus()
            for ch in "/help":
                await pilot.press(ch)
            await pilot.pause()
            assert not popup.visible
            await pilot.press("tab")
            await pilot.pause()
            assert inp.text == "/help ", f"Tab 应补尾随空格（text={inp.text!r}）"
            assert app._first_input is True, "Tab 补全不应发送"

    asyncio.run(check())


def test_prefix_enter_still_completes() -> None:
    """前缀真补全（选中项 != 当前词）：Enter 补全选中项、不发送。"""

    async def check() -> None:
        app = EngramTUI(_fake_runtime())
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            inp = app.query_one("#welcome-input")
            inp.focus()
            for ch in "/ro":
                await pilot.press(ch)
            await pilot.pause()
            popup = app.query_one("#welcome-completion", SuggestionPopup)
            assert popup.visible, "有增益候选浮层应展示"
            await pilot.press("enter")
            await pilot.pause()
            assert inp.text == "/rounds ", f"Enter 应补全为 '/rounds '（text={inp.text!r}）"
            assert app._first_input is True, "补全场景 Enter 不应发送"

    asyncio.run(check())
