from __future__ import annotations

import asyncio
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.tools import tool
from rich.console import Console

from engram.backend.agents.agent_tools.mcp_metadata import count_mcp_tools, tag_mcp_tool
from engram.backend.agents.capabilities.registry import CapabilityRegistry
from engram.backend.agents.mcp import McpConfig, McpManager, McpServerConfig
from engram.backend.app.cli.commands import handle_command
from engram.backend.app.tui.app import EngramTUI
from engram.backend.app.tui.conversation import ConversationLog
from engram.backend.app.tui.mcp_panel import McpPanel


@tool("mcp_weather")
def _mcp_weather(city: str) -> str:
    """weather"""
    return city


@tool("mcp_news")
def _mcp_news(topic: str) -> str:
    """news"""
    return topic


def test_cmd_tools_and_count_mcp_tools_reflect_runtime_tools() -> None:
    """/tools 与 count_mcp_tools 真实反映 runtime 中已加载的 MCP 工具。"""
    tag_mcp_tool(_mcp_weather, server_name="srv1")
    cfg = McpConfig(servers={"srv1": McpServerConfig(name="srv1", transport="http", url="https://example.com")})
    mgr = McpManager(cfg)

    from engram.backend.agents.mcp import ToolEntry

    mgr.registry.register(ToolEntry(tool=_mcp_weather, source="mcp", server_name="srv1"))

    runtime = SimpleNamespace(
        mcp_manager=mgr,
        capability_registry=CapabilityRegistry(
            models={"researcher": FakeListChatModel(responses=["ok"])},
            tools={"mcp_weather": _mcp_weather, "web_search_mcp": _mcp_weather},
        ),
    )

    assert count_mcp_tools(runtime) == 1

    buf = StringIO()
    console = Console(file=buf, force_terminal=False, width=120)
    handle_command("/tools", console, None, {}, runtime)
    out = buf.getvalue()
    assert "mcp_weather" in out
    assert "(mcp)" in out
    assert "web_search_mcp" not in out


def test_tui_mcp_count_and_slash_mcp_reload_updates_runtime_and_ui(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """EngramTUI 启动显示真实 MCP 工具数，执行 /mcp reload 消费 pending 并更新计数与日志。"""
    from engram.backend.app.bootstrap import bootstrap_runtime

    yaml_path = tmp_path / "mcp_servers.yaml"
    yaml_path.write_text(
        "servers:\n"
        "  srv1:\n"
        "    transport: http\n"
        "    url: https://srv1.example.com/mcp\n"
        "    enabled: true\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("ENGRAM_MCP_ENABLED", "true")
    monkeypatch.setenv("ENGRAM_MCP_CONFIG_PATH", str(yaml_path))
    monkeypatch.setenv("ENGRAM_MEMORY_USE", "")
    monkeypatch.setenv("ENGRAM_SANDBOX_USE", "")
    monkeypatch.setenv("ENGRAM_SKILL_ENABLED", "false")
    monkeypatch.setenv("ENGRAM_MULTIAGENT_ENABLED", "false")
    monkeypatch.setenv("ENGRAM_LOGS_ROOT", str(tmp_path / "logs"))

    class _FakeClient:
        def __init__(self, connections: dict) -> None:
            self._name = next(iter(connections.keys()))

        async def get_tools(self):
            if self._name == "srv1":
                return [_mcp_weather]
            return [_mcp_news]

        async def __aexit__(self, *args):
            return None

    fake_llm = FakeListChatModel(responses=["ok"])
    fake_leader = MagicMock()
    fake_leader.graph = MagicMock()

    with patch(
        "engram.backend.agents.mcp.loader.MultiServerMCPClient",
        side_effect=_FakeClient,
    ), patch(
        "engram.backend.agents.config.model_router.ModelRouter.build_single",
        return_value=fake_llm,
    ), patch(
        "engram.backend.app.bootstrap.make_lead_agent",
        return_value=fake_leader,
    ):
        runtime = bootstrap_runtime(provider="deepseek", model="fake")

        async def _check() -> None:
            app = EngramTUI(runtime=runtime)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause()
                assert app.cli_state["mcp_count"] == 1
                assert "1 MCP tools" in str(app.query_one("#tip").render())

                # 更新 YAML 新增 srv2（共 2 个工具）并执行 /mcp reload
                yaml_path.write_text(
                    "servers:\n"
                    "  srv1:\n"
                    "    transport: http\n"
                    "    url: https://srv1.example.com/mcp\n"
                    "    enabled: true\n"
                    "  srv2:\n"
                    "    transport: http\n"
                    "    url: https://srv2.example.com/mcp\n"
                    "    enabled: true\n",
                    encoding="utf-8",
                )
                app._enter_conversation_mode()
                app._handle_command("/mcp reload")
                await pilot.pause()

                assert app.cli_state["pending_mcp_reload"] is None
                assert app.cli_state["mcp_count"] == 2
                assert "2 MCP tools" in str(app.query_one("#tip").render())
                assert "mcp_news" in app.runtime.capability_registry.tools
                conv = app.query_one(ConversationLog)
                rendered = "\n".join(line.text for line in conv.lines)
                assert "MCP tools reloaded (2 MCP tools)" in rendered

        asyncio.run(_check())


def test_mcp_panel_no_legacy_radioset_and_syncs_app_runtime(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """McpPanel 无 RadioSet 样式/过时按键提示，_do_add 同步更新 app.runtime 与计数。"""
    assert "RadioSet" not in McpPanel.DEFAULT_CSS

    from engram.backend.app.bootstrap import bootstrap_runtime

    yaml_path = tmp_path / "mcp_servers.yaml"
    yaml_path.write_text("servers: {}\n", encoding="utf-8")

    monkeypatch.setenv("ENGRAM_MCP_ENABLED", "true")
    monkeypatch.setenv("ENGRAM_MCP_CONFIG_PATH", str(yaml_path))
    monkeypatch.setenv("ENGRAM_MEMORY_USE", "")
    monkeypatch.setenv("ENGRAM_SANDBOX_USE", "")
    monkeypatch.setenv("ENGRAM_SKILL_ENABLED", "false")
    monkeypatch.setenv("ENGRAM_MULTIAGENT_ENABLED", "false")
    monkeypatch.setenv("ENGRAM_LOGS_ROOT", str(tmp_path / "logs"))

    class _FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def get_tools(self):
            return [_mcp_news]

        async def __aexit__(self, *args):
            return None

    fake_llm = FakeListChatModel(responses=["ok"])
    fake_leader = MagicMock()
    fake_leader.graph = MagicMock()

    with patch(
        "engram.backend.agents.mcp.loader.MultiServerMCPClient",
        side_effect=_FakeClient,
    ), patch(
        "engram.backend.agents.config.model_router.ModelRouter.build_single",
        return_value=fake_llm,
    ), patch(
        "engram.backend.app.bootstrap.make_lead_agent",
        return_value=fake_leader,
    ):
        runtime = bootstrap_runtime(provider="deepseek", model="fake")

        async def _check() -> None:
            app = EngramTUI(runtime=runtime)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause()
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

                assert "mcp_news" in app.runtime.capability_registry.tools
                assert app.cli_state["mcp_count"] == 1
                assert len(app.cli_state["mcp_servers"]) == 1
                assert app.cli_state["mcp_servers"][0]["name"] == "added_http"

        asyncio.run(_check())
