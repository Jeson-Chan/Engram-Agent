from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.tools import tool

from engram.backend.agents.agent_tools.mcp_metadata import MCP_SERVER_METADATA_KEY, is_mcp_tool
from engram.backend.agents.mcp import McpConfig, McpManager, McpServerConfig, ToolEntry, ToolRegistry


@tool("mcp_alpha")
def _mcp_alpha(q: str) -> str:
    """alpha"""
    return q


@tool("builtin_beta")
def _builtin_beta(q: str) -> str:
    """beta"""
    return q


@tool("sandbox_bash")
def _sandbox_bash(cmd: str) -> str:
    """bash"""
    return cmd


def test_loader_tags_registered_mcp_tools() -> None:
    """McpLoader._register_tools 为工具打上 MCP 标记（is_mcp_tool == True）。"""
    cfg = McpConfig(
        servers={"srv1": McpServerConfig(name="srv1", transport="http", url="https://example.com")}
    )
    reg = ToolRegistry(cfg)
    mgr = McpManager(cfg)

    class _FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def get_tools(self):
            return [_mcp_alpha]

    with patch("engram.backend.agents.mcp.loader.MultiServerMCPClient", side_effect=_FakeClient):
        loaded = asyncio.run(mgr._loader.load_startup())

    assert len(loaded) == 1
    assert is_mcp_tool(loaded[0]) is True
    assert loaded[0].metadata[MCP_SERVER_METADATA_KEY] == "srv1"


def test_registry_and_manager_sources_filtering() -> None:
    """ToolRegistry.get_tools_by_group 支持 sources 过滤；McpManager.get_tools 默认只导出 MCP 工具。"""
    cfg = McpConfig(core_tools=["mcp_alpha", "builtin_beta"])
    mgr = McpManager(cfg)
    mgr.registry.register(ToolEntry(tool=_mcp_alpha, source="mcp", server_name="srv1"))
    mgr.register_external_tools(
        builtin_tools=[_builtin_beta],
        sandbox_tools=[_sandbox_bash],
    )

    # 默认兼容：不传 sources 返回全部匹配 group 的工具
    all_core = mgr.registry.get_tools_by_group(["core"])
    assert {t.name for t in all_core} == {"mcp_alpha", "builtin_beta"}

    # 传 sources={"mcp"} 只返回 MCP 工具
    mcp_only = mgr.registry.get_tools_by_group(["core", "deferred", "sandbox"], sources={"mcp"})
    assert [t.name for t in mcp_only] == ["mcp_alpha"]

    # McpManager.get_tools 默认仅导出 MCP 工具
    exported = mgr.get_tools(["core", "deferred"])
    assert [t.name for t in exported] == ["mcp_alpha"]


def test_bootstrap_injects_builtin_and_sandbox_into_tool_registry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """bootstrap_runtime 将 builtin 与 sandbox 工具注入 McpManager.registry 供 fallback_chains 解析。"""
    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    from engram.backend.app.bootstrap import bootstrap_runtime

    yaml_path = tmp_path / "mcp_servers.yaml"
    yaml_path.write_text(
        "servers:\n"
        "  srv1:\n"
        "    transport: http\n"
        "    url: https://example.com/mcp\n"
        "    enabled: true\n"
        "fallback_chains:\n"
        "  mcp_alpha:\n"
        "    - srv1:mcp_alpha\n"
        "    - builtin:read_snapshot\n"
        "    - sandbox:bash\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("ENGRAM_MCP_ENABLED", "true")
    monkeypatch.setenv("ENGRAM_MCP_CONFIG_PATH", str(yaml_path))
    monkeypatch.setenv("ENGRAM_MEMORY_USE", "")
    monkeypatch.setenv("ENGRAM_SANDBOX_USE", "engram.backend.agents.sandbox.local.local_sandbox_provider:LocalSandboxProvider")
    monkeypatch.setenv("ENGRAM_SKILL_ENABLED", "false")
    monkeypatch.setenv("ENGRAM_MULTIAGENT_ENABLED", "false")
    monkeypatch.setenv("ENGRAM_LOGS_ROOT", str(tmp_path / "logs"))

    class _FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def get_tools(self):
            return [_mcp_alpha]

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

    reg = runtime.mcp_manager.registry
    assert reg._resolve_candidate("builtin:read_snapshot") is not None
    assert reg._resolve_candidate("sandbox:bash") is not None
    assert reg._resolve_candidate("srv1:mcp_alpha") is not None
    # McpManager.get_tools 仍然只返回 MCP 工具
    assert [t.name for t in runtime.mcp_manager.get_tools(["core", "deferred"])] == ["mcp_alpha"]
