"""TUI 研究驾驶舱回归 — tui-research-cockpit（任务 6.1/6.2/6.3/6.4）。

- 缺陷 H：弹层 Escape priority——焦点在输入控件时 Esc 也能关闭
  （McpPanel / SessionSwitcher / CockpitPanel 全覆盖）
- SessionSwitcher：离线网关显示离线态 + 新建会话项；选择新建 → 新 thread
- 驾驶舱面板：离线网关显式空态；在线数据渲染（monkeypatch 网关返回）
- 会话切换：headless EngramTUI Ctrl+K → 新建会话 → active_thread_id 变化
"""

from __future__ import annotations

import asyncio
from typing import Any

from textual.app import App
from textual.widgets import TextArea

from engram.backend.app.tui.app import EngramTUI
from engram.backend.app.tui.mcp_panel import McpPanel
from engram.backend.app.tui.cockpit import (
    GatewayClient,
    InspectorPanel,
    MemoryPanel,
    RunTimelinePanel,
    SessionSwitcher,
)


def _offline_gateway() -> GatewayClient:
    """指向必然拒绝连接的端口（127.0.0.1:1 不监听）。"""
    return GatewayClient(base_url="http://127.0.0.1:1")


class _PanelApp(App):
    """承载弹层的最小宿主。"""

    def __init__(self, screen_factory) -> None:
        super().__init__()
        self._factory = screen_factory

    def compose(self):
        yield TextArea(id="host-input")

    def on_mount(self) -> None:
        self.push_screen(self._factory())


async def _run(app: App) -> Any:
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        return pilot


def test_mcp_panel_escape_closes_with_input_focus():
    """缺陷 H 回归（CommandPalette 已删，McpPanel 承接同型验证）：面板 + 输入焦点 → Esc 关闭。"""

    async def check() -> None:
        app = _PanelApp(lambda: McpPanel(None))
        async with app.run_test(size=(100, 30)) as pilot:
            app.query_one("#host-input", TextArea).focus()
            await pilot.pause()
            from engram.backend.app.tui.mcp_panel import McpPanel as _MP
            assert isinstance(app.screen, _MP)
            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, _MP)  # 已关闭

    asyncio.run(check())


def test_cockpit_panels_escape_priority():
    """驾驶舱弹层 Esc（含输入焦点）可关闭。"""

    async def check() -> None:
        for factory in (
            lambda: SessionSwitcher(_offline_gateway(), "default-user"),
            lambda: MemoryPanel(_offline_gateway(), "default-user"),
            lambda: RunTimelinePanel(_offline_gateway(), "sess-x"),
            lambda: InspectorPanel(_offline_gateway(), {}),
        ):
            app = _PanelApp(factory)
            async with app.run_test(size=(100, 30)) as pilot:
                app.query_one("#host-input", TextArea).focus()
                await pilot.pause()
                await pilot.press("escape")
                await pilot.pause()
                assert not isinstance(
                    app.screen,
                    (SessionSwitcher, MemoryPanel, RunTimelinePanel, InspectorPanel),
                )

    asyncio.run(check())


async def _wait_for(obj, attr: str, timeout: float = 8.0) -> None:
    """等 thread worker 渲染完成（属性非空即就绪）。"""
    import time as _t

    deadline = _t.monotonic() + timeout
    while not getattr(obj, attr, None):
        if _t.monotonic() > deadline:
            return  # 超时：交由断言给出明确失败
        await asyncio.sleep(0.05)


async def _wait_list_items(switcher, count: int, timeout: float = 8.0) -> None:
    """等 switcher 列表渲染出至少 count 个子项，且子项内部 Label 已挂载
    （ListItem 的 children 在 mount 周期后才填充——两层时序）。"""
    import time as _t

    deadline = _t.monotonic() + timeout
    while True:
        items = switcher.query_one("#switcher-list").children
        ready = len(items) >= count and all(
            len(getattr(item, "children", [])) > 0 for item in items[:count]
        )
        if ready or _t.monotonic() > deadline:
            return
        await asyncio.sleep(0.05)


def test_session_switcher_offline_shows_offline_and_new():
    """离线网关：面板显式离线态；列表仍含新建会话项。"""

    async def check() -> None:
        app = _PanelApp(lambda: SessionSwitcher(_offline_gateway(), "default-user"))
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            switcher = app.screen
            assert isinstance(switcher, SessionSwitcher)
            await _wait_for(switcher, "offline_text")
            await _wait_list_items(switcher, 1)
            assert "离线" in switcher.offline_text
            items = switcher.query_one("#switcher-list").children
            assert len(items) == 1  # 仅"新建会话"项
            assert "新建" in str(items[0].children[0].render())
            # 选择最后一项 → dismiss("__new__")
            await pilot.press("down", "enter")
            await pilot.pause()

    asyncio.run(check())


def test_memory_panel_renders_gateway_data(monkeypatch):
    """在线数据：统计行 + 记忆列表（surface-parity：列表可选中删除）。"""

    async def check() -> None:
        gw = _offline_gateway()
        monkeypatch.setattr(
            gw, "memory_stats",
            lambda user: {"total": 6, "hot": 2, "cold": 4, "forgotten": 1, "consolidation": 1},
        )
        monkeypatch.setattr(
            gw, "memory_traces",
            lambda user, q=None: [
                {"type": "episodic", "layer": "hot", "content": "alice 的记忆", "forgotten": False},
                {"type": "semantic", "layer": "cold", "content": "巩固知识", "forgotten": True},
            ],
        )
        app = _PanelApp(lambda: MemoryPanel(gw, "default-user"))
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await _wait_for(app.screen, "rendered_text")
            content = app.screen.rendered_text
            assert "全部 6" in content and "热 2" in content and "冷 4" in content
            # 记忆条目改由 ListView 渲染（保持渲染内容可读）
            for _ in range(200):
                lv_items = app.screen.query_one("#memory-list").children
                if len(lv_items) >= 2:
                    break
                await asyncio.sleep(0.02)
            texts = "\n".join(str(i.children[0].render()) for i in lv_items)
            assert "alice 的记忆" in texts
            assert "[已遗忘]" in texts

    asyncio.run(check())


def test_run_timeline_renders_gateway_data(monkeypatch):
    async def check() -> None:
        gw = _offline_gateway()
        monkeypatch.setattr(
            gw, "runs",
            lambda sid: [
                {"run_id": "run-abc123", "status": "success"},
                {"run_id": "run-def456", "status": "error"},
            ],
        )
        monkeypatch.setattr(
            gw, "run_events",
            lambda rid: {
                "run_id": rid, "status": "success",
                "events": [
                    {"event_id": "e1", "event_type": "run.started", "payload": {}, "created_at": "2026-11-16T10:00:01"},
                    {"event_id": "e2", "event_type": "tool.started", "payload": {"tool": "bash"}, "created_at": "2026-11-16T10:00:05"},
                ],
            },
        )
        app = _PanelApp(lambda: RunTimelinePanel(gw, "sess-1"))
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await pilot.pause()  # worker 渲染节拍
            content = app.screen.rendered_text
            assert "run-abc123" in content
            assert "success" in content and "error" in content
            assert "tool.started" in content

    asyncio.run(check())


def _stub_tui() -> EngramTUI:
    gw = _offline_gateway()
    app = EngramTUI(gateway_client=gw)
    app.active_thread_id = "thread-orig-0001"
    return app


def test_tui_session_switch_new_thread():
    """headless EngramTUI：Ctrl+K → 新建会话 → Gateway 创建新会话并更新 active_thread_id。"""

    async def check() -> None:
        app = _stub_tui()
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            original_thread = app.active_thread_id
            app._gateway = _offline_gateway()
            app._gateway.sessions = lambda user=None: []
            app._gateway.create_session = (
                lambda thread_id=None, title="会话 2", user_id="default-user": {
                    "session_id": "sess-new-2",
                    "thread_id": "thread-new-0002",
                    "user_id": user_id,
                    "metadata": {"title": title},
                }
            )
            await pilot.press("ctrl+k")
            await pilot.pause()
            assert isinstance(app.screen, SessionSwitcher)
            await _wait_list_items(app.screen, 1)
            await pilot.press("down", "enter")
            await pilot.pause()
            assert app.active_thread_id != original_thread
            assert app.active_thread_id == "thread-new-0002"
            assert app._gateway_session_id == "sess-new-2"

    asyncio.run(check())


def test_tui_cockpit_bindings_open_panels():
    """Ctrl+O / Ctrl+G / Ctrl+U 打开对应面板（新键位避开 CR/LF 别名——review medium）。"""

    async def check() -> None:
        app = _stub_tui()
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            app._gateway = _offline_gateway()
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert isinstance(app.screen, RunTimelinePanel)
            await pilot.press("escape")
            await pilot.pause()

            await pilot.press("ctrl+g")
            await pilot.pause()
            assert isinstance(app.screen, MemoryPanel)
            await pilot.press("escape")
            await pilot.pause()

            await pilot.press("ctrl+u")
            await pilot.pause()
            assert isinstance(app.screen, InspectorPanel)
            await pilot.press("escape")
            await pilot.pause()

    asyncio.run(check())


def test_tui_session_switch_dismiss_record_switches_thread():
    """选已有会话：dismiss 记录 dict → thread 切换 + 进入对话态（review medium：旧实现
    二次 HTTP 拉列表且 welcome-mode 下写隐藏 log）。"""

    async def check() -> None:
        app = _stub_tui()
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            app._on_session_picked({
                "session_id": "sess-picked",
                "thread_id": "thread-picked-77",
                "user_id": "default-user",
                "metadata": {"title": "已有会话"},
            })
            await pilot.pause()
            assert app.active_thread_id == "thread-picked-77"
            assert app._gateway_session_id == "sess-picked"
            assert app.has_class("conversation-mode")  # 脱离隐藏的欢迎态
            assert not app.has_class("welcome-mode")

    asyncio.run(check())


def test_tui_draft_not_lost_when_opening_panel():
    """打开面板不丢失输入草稿（spec：快捷键打开面板不丢失当前输入草稿）。"""

    async def check() -> None:
        app = _stub_tui()
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            app._gateway = _offline_gateway()
            input_widget = app.query_one("#welcome-input")
            input_widget.text = "未发送的草稿"
            await pilot.pause()
            await pilot.press("ctrl+u")
            await pilot.pause()
            assert isinstance(app.screen, InspectorPanel)
            await pilot.press("escape")
            await pilot.pause()
            assert app.query_one("#welcome-input").text == "未发送的草稿"

    asyncio.run(check())


# ---- 会话注册 + 离线回退（fix-tui-smoke-issues 方案 A）----

def test_switcher_offline_fallback_lists_threads():
    """网关离线 → 回退 fallback thread 列表（标题降级为 id 前缀）。"""

    async def check() -> None:
        gw = _offline_gateway()
        app = _PanelApp(lambda: SessionSwitcher(
            gw, "default-user",
            fallback_threads=["thread-aaa-0001", "thread-bbb-0002"],
        ))
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            switcher = app.screen
            await _wait_list_items(switcher, 3)  # 2 个回退项 + 新建
            labels = [str(item.children[0].render())
                      for item in switcher.query_one("#switcher-list").children]
            assert any("thread-aaa-0001"[-12:] in label for label in labels)
            assert any("（本地）" in label for label in labels)
            assert any("新建会话" in label for label in labels)

    asyncio.run(check())


def test_switcher_online_shows_gateway_sessions():
    """网关在线 → 网关列表（回退不参与）。"""

    async def check() -> None:
        gw = _offline_gateway()
        monkey_sessions = [{"session_id": "sess-gw", "thread_id": "thread-gw",
                            "user_id": "u", "metadata": {"title": "网关会话"}}]
        # 在线 stub：sessions 返回列表
        gw.sessions = lambda user: monkey_sessions
        app = _PanelApp(lambda: SessionSwitcher(
            gw, "default-user",
            fallback_threads=["thread-aaa-0001"],
        ))
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            switcher = app.screen
            await _wait_list_items(switcher, 2)  # 1 网关项 + 新建
            labels = [str(item.children[0].render())
                      for item in switcher.query_one("#switcher-list").children]
            assert any("网关会话" in label for label in labels)
            assert not any("（本地）" in label for label in labels), "在线时回退列表不参与"

    asyncio.run(check())


def test_tui_registers_new_session_to_gateway(monkeypatch):
    """__new__ 新建会话 → 调用 create_session 注册（幂等钩子）。"""

    async def check() -> None:
        app = _stub_tui()
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            calls: list[tuple[str | None, str]] = []
            app._gateway = _offline_gateway()
            app._gateway.create_session = (
                lambda thread_id=None, title="", user_id="default-user": calls.append((thread_id, title)) or {
                    "session_id": "sess-1", "thread_id": thread_id or "thread-created-1",
                }
            )
            app._gateway.sessions = lambda user: []
            await pilot.press("ctrl+k")
            await pilot.pause()
            await _wait_list_items(app.screen, 1)
            await pilot.press("down", "enter")  # 选新建
            await pilot.pause()
            assert calls, "新建会话应触发网关注册"
            assert app.active_thread_id == "thread-created-1"
            assert app._gateway_session_id == "sess-1"

    asyncio.run(check())


def test_register_gateway_session_offline_silent():
    """注册失败（网关离线）静默：不冒泡、_gateway_session_id 保持 None。"""
    app = _stub_tui()
    app._gateway = _offline_gateway()
    app._register_gateway_session()  # 不应抛异常
    assert app._gateway_session_id is None


def test_list_thread_ids_dedupes_recent_first():
    """checkpointer thread 列表：distinct 保序（最近优先）。"""
    from engram.backend.app.tui.checkpoint_threads import list_thread_ids

    class FakeCheckpointer:
        def list(self, config):
            for tid in ["thread-b", "thread-a", "thread-b", "thread-c"]:
                yield {"configurable": {"thread_id": tid}}

    assert list_thread_ids(FakeCheckpointer(), limit=30) == ["thread-b", "thread-a", "thread-c"]


# ---- Ctrl+O 假离线修复（fix-tui-smoke-issues 补录）----

async def _wait_rendered(panel, timeout: float = 8.0) -> None:
    """等 RunTimelinePanel worker 完成（rendered_text 非空）。"""
    import time as _t

    deadline = _t.monotonic() + timeout
    while not panel.rendered_text:
        if _t.monotonic() > deadline:
            raise AssertionError("timeout waiting rendered_text")
        await asyncio.sleep(0.02)



def test_timeline_reconciles_by_thread_when_no_session():
    """无 session_id 但网关注册表里有本 thread → 自愈对账拉数据，不显示离线。"""

    async def check() -> None:
        gw = _offline_gateway()
        gw.sessions = lambda user=None: [
            {"session_id": "sess-found", "thread_id": "thread-match",
             "user_id": "u", "metadata": {}},
        ]
        gw.runs = lambda sid: [{"run_id": "run-1", "status": "success"}]
        gw.run_events = lambda rid: {"events": []}
        app = _PanelApp(lambda: RunTimelinePanel(gw, None, thread_id="thread-match"))
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            panel = app.screen
            await _wait_rendered(panel)
            assert "离线" not in panel.rendered_text
            assert "run-1" in panel.rendered_text

    asyncio.run(check())


def test_timeline_unregistered_shows_not_offline():
    """注册表里没有本 thread → "未注册"提示，而非离线文案。"""

    async def check() -> None:
        gw = _offline_gateway()
        gw.sessions = lambda user=None: []
        app = _PanelApp(lambda: RunTimelinePanel(gw, None, thread_id="thread-orphan"))
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            panel = app.screen
            await _wait_rendered(panel)
            assert "离线" not in panel.rendered_text
            assert "未注册" in panel.rendered_text

    asyncio.run(check())


def test_timeline_true_offline_still_reports():
    """注册表请求本身失败（真离线）→ 保留离线文案。"""

    async def check() -> None:
        gw = _offline_gateway()  # sessions/runs 全部失败
        app = _PanelApp(lambda: RunTimelinePanel(gw, None, thread_id="thread-x"))
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            panel = app.screen
            await _wait_rendered(panel)
            assert "离线" in panel.rendered_text

    asyncio.run(check())


def test_timeline_with_session_still_works():
    """已有 session_id 的路径不变（回归）。"""

    async def check() -> None:
        gw = _offline_gateway()
        gw.runs = lambda sid: []
        app = _PanelApp(lambda: RunTimelinePanel(gw, "sess-x", thread_id="thread-x"))
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            panel = app.screen
            await _wait_rendered(panel)
            assert "本会话还没有运行" in panel.rendered_text

    asyncio.run(check())


# ---- 加载态契约（fix-skill-command-and-panel-polish）----

def test_switcher_online_clears_loading_and_no_empty_hint():
    """在线有会话：加载区消失、无空态提示、列表含会话项。"""

    async def check() -> None:
        gw = _offline_gateway()
        gw.sessions = lambda user=None: [
            {"session_id": "s1", "thread_id": "t1", "user_id": "u",
             "metadata": {"title": "会话一"}},
        ]
        app = _PanelApp(lambda: SessionSwitcher(gw, "default-user"))
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            sw = app.screen
            await _wait_list_items(sw, 2)
            loading = sw.query_one("#switcher-loading")
            assert loading.display is False, "数据到达后加载区应隐藏"
            status = str(sw.query_one("#switcher-status").render())
            assert "暂无历史会话" not in status
            labels = [str(it.children[0].render()) for it in sw.query_one("#switcher-list").children]
            assert any("会话一" in label for label in labels)

    asyncio.run(check())


def test_switcher_empty_shows_empty_hint():
    """在线无会话：加载清除 + 空态提示 + 仅新建项。"""

    async def check() -> None:
        gw = _offline_gateway()
        gw.sessions = lambda user=None: []
        app = _PanelApp(lambda: SessionSwitcher(gw, "default-user"))
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            sw = app.screen
            await _wait_list_items(sw, 1)
            assert sw.query_one("#switcher-loading").display is False
            status = str(sw.query_one("#switcher-status").render())
            assert "暂无历史会话" in status
            labels = [str(it.children[0].render()) for it in sw.query_one("#switcher-list").children]
            assert len(labels) == 1 and "新建会话" in labels[0]

    asyncio.run(check())


def test_switcher_offline_clears_loading():
    """真离线：加载清除 + 离线提示呈现。"""

    async def check() -> None:
        gw = _offline_gateway()
        app = _PanelApp(lambda: SessionSwitcher(gw, "default-user"))
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            sw = app.screen
            await _wait_list_items(sw, 1)
            assert sw.query_one("#switcher-loading").display is False
            assert "离线" in str(sw.query_one("#switcher-status").render())

    asyncio.run(check())


def test_memory_panel_status_badges_detail_and_filters():
    """MemoryPanel 渲染四态徽章、强度条、详情预览与 t/f/l 快捷过滤。"""
    from engram.backend.app.i18n import get_locale, set_locale

    prev_lang = get_locale()
    set_locale("zh")

    async def check() -> None:
        gw = _offline_gateway()
        traces = [
            {
                "id": "m-act",
                "content": "喜欢深色工业风终端界面",
                "type": "episodic",
                "layer": "hot",
                "strength": 0.85,
                "access_count": 3,
                "status": "active",
                "forgotten": False,
                "consolidated": False,
            },
            {
                "id": "m-cons",
                "content": "默认代码风格偏向函数式早返回",
                "type": "semantic",
                "layer": "cold",
                "strength": 0.72,
                "access_count": 5,
                "status": "consolidated",
                "forgotten": False,
                "consolidated": True,
                "consolidated_from_count": 2,
            },
            {
                "id": "m-fad",
                "content": "临时讨论过的旧接口字段",
                "type": "episodic",
                "layer": "cold",
                "strength": 0.22,
                "access_count": 0,
                "status": "fading",
                "forgotten": False,
                "consolidated": False,
            },
            {
                "id": "m-forg",
                "content": "已失效的一次性凭证路径",
                "type": "procedural",
                "layer": "cold",
                "strength": 0.05,
                "access_count": 0,
                "status": "forgotten",
                "forgotten": True,
                "consolidated": False,
            },
        ]
        gw.memory_stats = lambda user_id: {
            "total": 4,
            "hot": 1,
            "cold": 3,
            "active": 1,
            "consolidation": 1,
            "fading": 1,
            "forgotten": 1,
        }
        gw.memory_traces = lambda user_id, q=None, type=None, status=None, layer=None: [
            tr
            for tr in traces
            if (not type or tr["type"] == type)
            and (not status or tr["status"] == status)
            and (not layer or tr["layer"] == layer)
            and (not q or q in tr["content"])
        ]

        app = _PanelApp(lambda: MemoryPanel(gw, "alice"))
        async with app.run_test(size=(120, 34)) as pilot:
            await pilot.pause()
            panel = app.screen
            await _wait_rendered(panel)
            assert "全部 4" in panel.rendered_text
            content_text = str(panel.query_one("#memory-content").render())
            assert "● 活跃 1" in content_text
            assert "◆ 巩固 1" in content_text
            assert "◐ 衰减 1" in content_text
            assert "✕ 遗忘 1" in content_text

            items = list(panel.query_one("#memory-list").children)
            assert len(items) == 4
            row_texts = [str(it.children[0].render()) for it in items]
            assert any("● 活跃" in r and "0.85" in r for r in row_texts)
            assert any("◆ 巩固" in r and "semantic/cold" in r for r in row_texts)
            assert any("◐ 衰减" in r for r in row_texts)
            assert any("✕ 遗忘" in r and "[已遗忘]" in r for r in row_texts)

            detail_text = str(panel.query_one("#memory-detail").render())
            assert "m-act" in detail_text
            assert "喜欢深色工业风终端界面" in detail_text

            async def _wait_memory_count(expected: int) -> None:
                for _ in range(40):
                    if len(list(panel.query_one("#memory-list").children)) == expected:
                        return
                    await pilot.pause(0.05)
                raise AssertionError(
                    f"expected {expected} memory items, got {len(list(panel.query_one('#memory-list').children))}"
                )

            # 按 f 切换 status 过滤 -> active，再按 4 次循环回到全部
            await pilot.press("f")
            await pilot.pause()
            assert panel._filter_status == "active"
            await _wait_memory_count(1)
            for _ in range(4):
                await pilot.press("f")
                await pilot.pause()
            assert panel._filter_status is None
            await _wait_memory_count(4)
            # 按 t 切换 type 过滤 -> episodic (2 条)
            await pilot.press("t")
            await pilot.pause()
            assert panel._filter_type == "episodic"
            await _wait_memory_count(2)

    try:
        asyncio.run(check())
    finally:
        set_locale(prev_lang)

