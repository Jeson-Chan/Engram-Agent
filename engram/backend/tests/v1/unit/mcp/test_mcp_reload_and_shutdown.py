from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.tools import tool

from engram.backend.agents.mcp import build_mcp_manager


@tool("old_mcp_search")
def _old_mcp_search(q: str) -> str:
    """old"""
    return q


@tool("new_mcp_fetch")
def _new_mcp_fetch(url: str) -> str:
    """new"""
    return url


def test_mcp_manager_refresh_reloads_yaml_and_clears_removed_tools(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """McpManager.refresh() 重读 YAML、关闭旧连接并清除已移除旧工具。"""
    yaml_path = tmp_path / "mcp_servers.yaml"
    yaml_path.write_text(
        "servers:\n"
        "  srv_old:\n"
        "    transport: http\n"
        "    url: https://old.example.com/mcp\n"
        "    enabled: true\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("ENGRAM_MCP_ENABLED", "true")
    monkeypatch.setenv("ENGRAM_MCP_CONFIG_PATH", str(yaml_path))

    closed_clients: list[str] = []

    class _FakeClient:
        def __init__(self, connections: dict) -> None:
            self._name = next(iter(connections.keys()))

        async def get_tools(self):
            if self._name == "srv_old":
                return [_old_mcp_search]
            return [_new_mcp_fetch]

        async def __aexit__(self, *args):
            closed_clients.append(self._name)

    with patch("engram.backend.agents.mcp.loader.MultiServerMCPClient", side_effect=_FakeClient):
        mgr = build_mcp_manager()
        assert mgr is not None
        asyncio.run(mgr.load_startup())
        assert [t.name for t in mgr.get_tools(["core", "deferred"])] == ["old_mcp_search"]

        # 更新 YAML：移除 srv_old，新增 srv_new
        yaml_path.write_text(
            "servers:\n"
            "  srv_new:\n"
            "    transport: http\n"
            "    url: https://new.example.com/mcp\n"
            "    enabled: true\n",
            encoding="utf-8",
        )
        asyncio.run(mgr.refresh())

    assert "srv_old" in closed_clients
    assert [t.name for t in mgr.get_tools(["core", "deferred"])] == ["new_mcp_fetch"]
    assert mgr.registry.get("old_mcp_search") is None


def test_reload_mcp_tools_syncs_registry_metadata_and_leader_agent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """AppRuntime.reload_mcp_tools() 同步 capability_registry.tools 与 tool_metadata 且清除旧工具。"""
    from engram.backend.app.bootstrap import bootstrap_runtime

    yaml_path = tmp_path / "mcp_servers.yaml"
    yaml_path.write_text(
        "servers:\n"
        "  srv_old:\n"
        "    transport: http\n"
        "    url: https://old.example.com/mcp\n"
        "    enabled: true\n"
        "tool_metadata:\n"
        "  old_mcp_search:\n"
        "    typical_output_tokens: 900\n"
        "    source: mcp\n",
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
            if self._name == "srv_old":
                return [_old_mcp_search]
            return [_new_mcp_fetch]

        async def __aexit__(self, *args):
            return None

    fake_llm = FakeListChatModel(responses=["ok"])
    captured_tool_names: list[list[str]] = []

    def _fake_create_agent(*, tools=None, **kwargs):
        captured_tool_names.append([t.name for t in (tools or [])])
        return MagicMock()

    with patch(
        "engram.backend.agents.mcp.loader.MultiServerMCPClient",
        side_effect=_FakeClient,
    ), patch(
        "engram.backend.agents.config.model_router.ModelRouter.build_single",
        return_value=fake_llm,
    ), patch(
        "engram.backend.agents.leader.factory.create_agent",
        side_effect=_fake_create_agent,
    ):
        runtime = bootstrap_runtime(provider="deepseek", model="fake")
        assert "old_mcp_search" in runtime.capability_registry.tools
        assert "web_search_mcp" in runtime.capability_registry.tools
        assert "old_mcp_search" in runtime.config.context_governance.params.get("tool_metadata", {})

        # 更新 YAML 后热重载
        yaml_path.write_text(
            "servers:\n"
            "  srv_new:\n"
            "    transport: http\n"
            "    url: https://new.example.com/mcp\n"
            "    enabled: true\n"
            "tool_metadata:\n"
            "  new_mcp_fetch:\n"
            "    typical_output_tokens: 1200\n"
            "    source: mcp\n",
            encoding="utf-8",
        )
        reloaded = runtime.reload_mcp_tools()

    assert "old_mcp_search" not in reloaded.capability_registry.tools
    assert "web_search_mcp" not in reloaded.capability_registry.tools
    assert "new_mcp_fetch" in reloaded.capability_registry.tools
    meta = reloaded.config.context_governance.params.get("tool_metadata", {})
    assert "old_mcp_search" not in meta
    assert meta.get("new_mcp_fetch", {}).get("typical_output_tokens") == 1200
    # 最后一次重建 leader_agent 的工具列表含新工具、不含旧工具
    assert "new_mcp_fetch" in captured_tool_names[-1]
    assert "old_mcp_search" not in captured_tool_names[-1]


def test_bootstrap_registers_atexit_mcp_shutdown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """bootstrap_runtime 注册 atexit 钩子在退出时安全关闭 MCP 客户端。"""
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

    registered_callbacks: list = []

    fake_llm = FakeListChatModel(responses=["ok"])
    fake_leader = MagicMock()
    fake_leader.graph = MagicMock()

    with patch(
        "engram.backend.agents.config.model_router.ModelRouter.build_single",
        return_value=fake_llm,
    ), patch(
        "engram.backend.app.bootstrap.make_lead_agent",
        return_value=fake_leader,
    ), patch(
        "atexit.register",
        side_effect=lambda fn, *a, **kw: registered_callbacks.append(fn),
    ):
        runtime = bootstrap_runtime(provider="deepseek", model="fake")

    shutdown_mock = AsyncMock()
    runtime.mcp_manager.shutdown = shutdown_mock
    # 触发注册的 atexit 回调
    for cb in registered_callbacks:
        cb()
    assert shutdown_mock.await_count >= 1
