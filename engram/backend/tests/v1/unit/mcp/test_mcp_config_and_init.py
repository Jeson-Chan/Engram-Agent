from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest
from langchain_core.tools import tool

from engram.backend.agents.mcp import (
    McpConfig,
    McpManager,
    McpServerConfig,
    build_mcp_manager,
    load_mcp_config,
    save_mcp_config,
)
from engram.backend.agents.mcp import config as mcp_config_mod


@tool("dynamic_tool")
def _dynamic_tool(q: str) -> str:
    """dynamic tool"""
    return q


def test_relative_config_path_anchored_to_project_root_across_cwd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """非项目根 CWD 下，相对路径配置仍锚定到项目根目录。"""
    fake_root = tmp_path / "repo_root"
    other_cwd = tmp_path / "elsewhere"
    fake_root.mkdir()
    other_cwd.mkdir()

    monkeypatch.setattr(mcp_config_mod, "_PROJECT_ROOT", fake_root)
    monkeypatch.delenv("ENGRAM_MCP_CONFIG_PATH", raising=False)
    monkeypatch.chdir(other_cwd)

    cfg = McpConfig(
        servers={
            "remote": McpServerConfig(
                name="remote",
                transport="http",
                url="https://example.com/mcp",
            )
        }
    )
    save_mcp_config(cfg)

    expected_file = fake_root / ".engram" / "mcp_servers.yaml"
    assert expected_file.exists()
    assert not (other_cwd / ".engram" / "mcp_servers.yaml").exists()

    loaded = load_mcp_config()
    assert "remote" in loaded.servers
    assert loaded.servers["remote"].url == "https://example.com/mcp"


def test_build_mcp_manager_enabled_with_empty_servers_allows_dynamic_add(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """ENGRAM_MCP_ENABLED=true 且 servers 为空时返回 McpManager，支持动态添加首个 server。"""
    yaml_path = tmp_path / "mcp_servers.yaml"
    yaml_path.write_text("servers: {}\n", encoding="utf-8")

    monkeypatch.setenv("ENGRAM_MCP_ENABLED", "true")
    monkeypatch.setenv("ENGRAM_MCP_CONFIG_PATH", str(yaml_path))

    mgr = build_mcp_manager()
    assert isinstance(mgr, McpManager)
    assert mgr.list_servers() == []

    server = McpServerConfig(
        name="first_http",
        transport="http",
        url="https://example.com/mcp",
    )

    async def _fake_connect(srv: McpServerConfig):
        mgr._loader._register_tools(srv, [_dynamic_tool])
        return [_dynamic_tool]

    with patch.object(mgr._loader, "_connect_server", side_effect=_fake_connect):
        ok = asyncio.run(mgr.add_server(server))

    assert ok is True
    assert len(mgr.list_servers()) == 1
    assert mgr.list_servers()[0]["name"] == "first_http"
    reloaded = load_mcp_config(str(yaml_path))
    assert "first_http" in reloaded.servers
