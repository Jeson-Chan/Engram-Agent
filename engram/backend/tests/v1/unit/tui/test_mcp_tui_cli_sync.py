from __future__ import annotations

import asyncio
from io import StringIO
from types import SimpleNamespace
from typing import Any

from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.tools import tool
from rich.console import Console
from rich.table import Table
from textual.containers import VerticalScroll
from textual.widgets import Button, Static

from engram.backend.agents.agent_tools.mcp_metadata import count_mcp_tools, tag_mcp_tool
from engram.backend.agents.capabilities.registry import CapabilityRegistry
from engram.backend.agents.mcp import McpConfig, McpManager, McpServerConfig, ToolEntry
from engram.backend.app.cli.commands import handle_command
from engram.backend.app.i18n import t
from engram.backend.app.tui.app import EngramTUI
from engram.backend.app.tui.conversation import ConversationLog
from engram.backend.app.tui.mcp_panel import McpPanel


@tool("mcp_weather")
def _mcp_weather(city: str) -> str:
    """weather"""
    return city


class _StubGateway:
    def __init__(self, *, initial_servers: list[dict[str, Any]], initial_count: int) -> None:
        self.servers = list(initial_servers)
        self.mcp_tool_count = initial_count
        self.reloaded = False

    def status(self) -> dict[str, Any]:
        return {
            "model": "test-model",
            "provider": "fake",
            "mode": "lightweight",
            "context_window": 128000,
            "mcp_tool_count": self.mcp_tool_count,
            "mcp": list(self.servers),
            "skills": [],
            "models": [],
            "tools": [
                {"name": "mcp_weather", "description": "weather", "source": "mcp"},
                {"name": "web_search", "description": "search", "source": "builtin"},
            ],
            "startup_warnings": [],
            "default_max_loop_steps": 20,
        }

    def list_mcp_servers(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "servers": list(self.servers),
            "mcp_tool_count": self.mcp_tool_count,
        }

    def add_mcp_server(self, payload: dict[str, Any]) -> dict[str, Any]:
        entry = {
            "name": payload["name"],
            "transport": payload["transport"],
            "tool_count": 1,
            "health_state": "healthy",
        }
        self.servers.append(entry)
        self.mcp_tool_count += 1
        return {
            "added": True,
            "server": entry,
            "servers": list(self.servers),
            "mcp_tool_count": self.mcp_tool_count,
        }

    def reload_mcp(self) -> dict[str, Any]:
        self.reloaded = True
        self.servers.append(
            {"name": "srv2", "transport": "http", "tool_count": 1, "health_state": "healthy"}
        )
        self.mcp_tool_count = 2
        return {
            "reloaded": True,
            "servers": list(self.servers),
            "mcp_tool_count": self.mcp_tool_count,
        }


class _StubAsyncGateway:
    def __init__(self, sync_gw: _StubGateway) -> None:
        self._sync = sync_gw

    async def reload_mcp(self) -> dict[str, Any]:
        return self._sync.reload_mcp()

    async def aclose(self) -> None:
        return None


def test_cmd_tools_and_count_mcp_tools_reflect_runtime_tools() -> None:
    """count_mcp_tools 统计 runtime MCP 工具，/tools 展示 Gateway /status 返回的 MCP 工具。"""
    tag_mcp_tool(_mcp_weather, server_name="srv1")
    cfg = McpConfig(servers={"srv1": McpServerConfig(name="srv1", transport="http", url="https://example.com")})
    mgr = McpManager(cfg)
    mgr.registry.register(ToolEntry(tool=_mcp_weather, source="mcp", server_name="srv1"))

    runtime = SimpleNamespace(
        mcp_manager=mgr,
        capability_registry=CapabilityRegistry(
            models={"researcher": FakeListChatModel(responses=["ok"])},
            tools={"mcp_weather": _mcp_weather, "web_search_mcp": _mcp_weather},
        ),
    )
    assert count_mcp_tools(runtime) == 1

    gw = _StubGateway(initial_servers=[], initial_count=1)
    buf = StringIO()
    console = Console(file=buf, force_terminal=False, width=120)
    handle_command("/tools", console, None, {}, gw)
    out = buf.getvalue()
    assert "mcp_weather" in out
    assert "(mcp)" in out
    assert "web_search_mcp" not in out


def test_tui_mcp_count_and_slash_mcp_reload_updates_runtime_and_ui() -> None:
    """EngramTUI 启动从 Gateway /status 展示 MCP 工具数，/mcp reload 经 Gateway 刷新 UI。"""
    sync_gw = _StubGateway(
        initial_servers=[
            {"name": "srv1", "transport": "http", "tool_count": 1, "health_state": "healthy"}
        ],
        initial_count=1,
    )
    async_gw = _StubAsyncGateway(sync_gw)

    async def _check() -> None:
        app = EngramTUI(gateway_client=sync_gw, async_gateway_client=async_gw)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.1)
            assert app.cli_state["mcp_count"] == 1
            assert t("welcome.tip.mcp_count", count=1) in str(app.query_one("#tip").render())

            app._enter_conversation_mode()
            app._handle_command("/mcp reload")
            await pilot.pause(0.1)

            assert sync_gw.reloaded is True
            assert app.cli_state["pending_mcp_reload"] is None
            assert app.cli_state["mcp_count"] == 2
            assert t("welcome.tip.mcp_count", count=2) in str(app.query_one("#tip").render())
            conv = app.query_one(ConversationLog)
            rendered = "\n".join(line.text for line in conv.lines)
            assert "MCP tools reloaded (2 MCP tools)" in rendered

    asyncio.run(_check())


def test_mcp_panel_no_legacy_radioset_and_syncs_app_runtime() -> None:
    """McpPanel 无 RadioSet 样式，_do_add 经由 Gateway 添加并同步更新 TUI 状态与计数。"""
    assert "RadioSet" not in McpPanel.DEFAULT_CSS
    sync_gw = _StubGateway(initial_servers=[], initial_count=0)

    async def _check() -> None:
        app = EngramTUI(gateway_client=sync_gw, async_gateway_client=_StubAsyncGateway(sync_gw))
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.1)
            assert app.cli_state["mcp_count"] == 0

            app.action_toggle_mcp_panel()
            await pilot.pause()
            panel = app.screen
            assert isinstance(panel, McpPanel)
            hint_text = str(panel.query_one(".mcp-hint").render())
            assert "←→" not in hint_text

            panel.query_one("#mcp-transport-select").value = "http"
            panel.query_one("#mcp-name").value = "added_http"
            panel.query_one("#mcp-url-cmd").value = "https://added.example.com/mcp"
            await panel._do_add()
            await pilot.pause()

            assert app.cli_state["mcp_count"] == 1
            assert len(app.cli_state["mcp_servers"]) == 1
            assert app.cli_state["mcp_servers"][0]["name"] == "added_http"

    asyncio.run(_check())


def test_mcp_panel_scroll_and_footer_visibility_at_100x32() -> None:
    """McpPanel 在 100x32 终端下不截断底部按钮与状态栏，#mcp-body-scroll 存在且 _server_row 返回 Table。"""
    sync_gw = _StubGateway(
        initial_servers=[
            {"name": "very-long-mcp-server-alpha", "transport": "stdio", "tool_count": 3, "health_state": "healthy"},
            {"name": "srv2", "transport": "http", "tool_count": 2, "health_state": "healthy"},
            {"name": "srv3", "transport": "sse", "tool_count": 0, "health_state": "degraded"},
        ],
        initial_count=5,
    )

    async def _check() -> None:
        app = EngramTUI(gateway_client=sync_gw, async_gateway_client=_StubAsyncGateway(sync_gw))
        async with app.run_test(size=(100, 32)) as pilot:
            await pilot.pause(0.1)
            app.action_toggle_mcp_panel()
            await pilot.pause(0.15)
            panel = app.screen
            assert isinstance(panel, McpPanel)

            scroll = panel.query_one("#mcp-body-scroll", VerticalScroll)
            assert scroll is not None
            assert isinstance(panel._server_row(sync_gw.servers[0]), Table)

            for wid in ("#mcp-add-btn", "#mcp-cancel-btn", "#mcp-status"):
                widget = panel.query_one(wid, Button if wid.endswith("-btn") else Static)
                region = widget.region
                assert region.width > 0 and region.height > 0, f"{wid} region empty: {region}"
                assert region.x >= 0 and region.y >= 0, f"{wid} clipped top/left: {region}"
                assert region.right <= 100 and region.bottom <= 32, f"{wid} clipped outside 100x32: {region}"

    asyncio.run(_check())
