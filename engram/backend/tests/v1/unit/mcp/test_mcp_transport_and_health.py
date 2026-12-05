from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.tools import tool

from engram.backend.agents.mcp import McpConfig, McpManager, McpServerConfig


@tool("remote_http_tool")
def _remote_http_tool(q: str) -> str:
    """http tool"""
    return q


@tool("remote_sse_tool")
def _remote_sse_tool(q: str) -> str:
    """sse tool"""
    return q


def test_no_node_allows_http_and_sse_while_marking_npx_stdio_unhealthy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无 Node 环境时 http/sse 照常加载，stdio+npx 跳过并显式标 unhealthy。"""
    monkeypatch.setattr("engram.backend.agents.mcp.loader.shutil.which", lambda _: None)

    cfg = McpConfig(
        servers={
            "npx_srv": McpServerConfig(
                name="npx_srv",
                transport="stdio",
                command="npx",
                args=["-y", "some-mcp"],
                enabled=True,
            ),
            "http_srv": McpServerConfig(
                name="http_srv",
                transport="http",
                url="https://example.com/mcp",
                enabled=True,
            ),
            "sse_srv": McpServerConfig(
                name="sse_srv",
                transport="sse",
                url="https://example.com/sse",
                enabled=True,
            ),
        }
    )
    mgr = McpManager(cfg)

    class _FakeClient:
        def __init__(self, connections: dict) -> None:
            self._name = next(iter(connections.keys()))
            self._conn = connections[self._name]

        async def get_tools(self):
            if self._conn["transport"] == "streamable_http":
                return [_remote_http_tool]
            if self._conn["transport"] == "sse":
                return [_remote_sse_tool]
            raise AssertionError("stdio npx server should not be started without Node")

        async def __aexit__(self, *args):
            return None

    with patch("engram.backend.agents.mcp.loader.MultiServerMCPClient", side_effect=_FakeClient):
        loaded = asyncio.run(mgr._loader.load_startup())

    names = {t.name for t in loaded}
    assert names == {"remote_http_tool", "remote_sse_tool"}

    servers = {s["name"]: s for s in mgr.list_servers()}
    assert servers["npx_srv"]["health_state"] == "unhealthy"
    assert servers["npx_srv"]["tool_count"] == 0
    assert "Node" in servers["npx_srv"].get("error", "")
    assert servers["http_srv"]["health_state"] == "healthy"
    assert servers["http_srv"]["tool_count"] == 1
    assert servers["sse_srv"]["health_state"] == "healthy"
    assert servers["sse_srv"]["tool_count"] == 1


def test_startup_connection_failure_marks_server_unhealthy_with_sanitized_error() -> None:
    """启动连接失败（含凭证）的 server 在 list_servers() 中显式报 unhealthy。"""
    cfg = McpConfig(
        servers={
            "broken_http": McpServerConfig(
                name="broken_http",
                transport="http",
                url="https://broken.example.com/mcp",
                enabled=True,
            )
        }
    )
    mgr = McpManager(cfg)

    class _FailingClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def get_tools(self):
            raise RuntimeError("connect failed with Bearer secret_abc_123")

    with patch("engram.backend.agents.mcp.loader.MultiServerMCPClient", side_effect=_FailingClient):
        loaded = asyncio.run(mgr._loader.load_startup())

    assert loaded == []
    servers = mgr.list_servers()
    assert len(servers) == 1
    assert servers[0]["name"] == "broken_http"
    assert servers[0]["health_state"] == "unhealthy"
    assert "secret_abc_123" not in servers[0].get("error", "")
    assert "[REDACTED]" in servers[0].get("error", "")


def test_bootstrap_runtime_loads_http_mcp_without_npx(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """bootstrap_runtime 不再因缺少 npx 全局阻断 http MCP 加载。"""
    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    from engram.backend.app.bootstrap import bootstrap_runtime

    yaml_path = tmp_path / "mcp_servers.yaml"
    yaml_path.write_text(
        "servers:\n"
        "  remote_http:\n"
        "    transport: http\n"
        "    url: https://example.com/mcp\n"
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
    monkeypatch.setattr("engram.backend.agents.mcp.loader.shutil.which", lambda _: None)

    class _FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def get_tools(self):
            return [_remote_http_tool]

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

    assert runtime.mcp_manager is not None
    assert "remote_http_tool" in runtime.capability_registry.tools
