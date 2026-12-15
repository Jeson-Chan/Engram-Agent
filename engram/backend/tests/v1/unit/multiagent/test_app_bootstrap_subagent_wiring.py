"""Tests for app/bootstrap.py subagent wiring: _filter_registry_for_subagent + dynamic runtime_holder."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.tools import BaseTool

from engram.backend.agents.agent_tools.mcp_metadata import tag_mcp_tool
from engram.backend.agents.capabilities.registry import CapabilityRegistry
from engram.backend.agents.multiagent.metrics import InMemoryMultiAgentMetricsStore
from engram.backend.app.bootstrap import _filter_registry_for_subagent, bootstrap_runtime


class _DummyTool(BaseTool):
    name: str = "dummy"
    description: str = "dummy tool"

    def _run(self, query: str = "") -> str:
        return "ok"


def _tool(name: str, *, mcp: bool = False) -> BaseTool:
    t = _DummyTool(name=name, description=f"{name} desc")
    if mcp:
        tag_mcp_tool(t, server_name="srv")
    return t


def _full_registry() -> CapabilityRegistry:
    tools = {
        "web_search": _tool("web_search"),
        "read_file": _tool("read_file"),
        "bash": _tool("bash"),
        "present_files": _tool("present_files"),
        "save_memory": _tool("save_memory"),
        "delegate_to_subagent": _tool("delegate_to_subagent"),
        "delegate_to_codex": _tool("delegate_to_codex"),
        "mcp_fetch": _tool("mcp_fetch", mcp=True),
        "web_search_mcp": _tool("web_search_mcp", mcp=True),
    }
    return CapabilityRegistry(
        models={"researcher": FakeListChatModel(responses=["ok"])},
        tools=tools,
        reporter=MagicMock(),
        artifact_store=MagicMock(),
        sandbox_provider=MagicMock(),
        skill_store=MagicMock(),
        specialist_registry=MagicMock(),
        subagent_provider=MagicMock(),
        memory_provider=MagicMock(),
    )


def test_filter_registry_core_only_excludes_mcp_and_blocked():
    reg = _full_registry()
    filtered = _filter_registry_for_subagent(reg, ("core",))

    assert set(filtered.tools.keys()) == {"web_search", "read_file", "bash"}
    assert filtered.specialist_registry is None
    assert filtered.subagent_provider is None
    assert filtered.memory_provider is None
    assert filtered.models is reg.models
    assert filtered.sandbox_provider is reg.sandbox_provider


def test_filter_registry_core_and_mcp_includes_mcp_still_strips_blocked():
    reg = _full_registry()
    filtered = _filter_registry_for_subagent(reg, ("core", "mcp"))

    assert set(filtered.tools.keys()) == {
        "web_search",
        "read_file",
        "bash",
        "mcp_fetch",
        "web_search_mcp",
    }
    assert filtered.specialist_registry is None
    assert filtered.memory_provider is None


def test_filter_registry_all_keeps_everything_except_blocked():
    reg = _full_registry()
    filtered = _filter_registry_for_subagent(reg, ("all",))

    assert "mcp_fetch" in filtered.tools
    assert "web_search" in filtered.tools
    assert "delegate_to_subagent" not in filtered.tools
    assert "delegate_to_codex" not in filtered.tools
    assert "save_memory" not in filtered.tools
    assert "present_files" not in filtered.tools


def test_bootstrap_subagent_factory_tracks_runtime_switches_and_tool_groups(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setenv("ENGRAM_MCP_ENABLED", "false")
    monkeypatch.setenv("ENGRAM_MEMORY_USE", "")
    monkeypatch.setenv("ENGRAM_SANDBOX_USE", "")
    monkeypatch.setenv("ENGRAM_SKILL_ENABLED", "false")
    monkeypatch.setenv("ENGRAM_MULTIAGENT_ENABLED", "true")
    monkeypatch.setenv("ENGRAM_MULTIAGENT_SPECIALISTS", "subagent")
    monkeypatch.setenv("ENGRAM_MULTIAGENT_SUBAGENT_TOOL_GROUPS", "core")
    monkeypatch.setenv("ENGRAM_LOGS_ROOT", str(tmp_path / "logs"))

    llm_v1 = FakeListChatModel(responses=["v1"])
    llm_v2 = FakeListChatModel(responses=["v2"])
    captured_create_calls: list[dict] = []

    def _fake_create_agent(*, model=None, tools=None, system_prompt="", **kwargs):
        captured_create_calls.append({
            "model": model,
            "tool_names": [t.name for t in (tools or [])],
            "system_prompt": system_prompt,
        })
        return MagicMock()

    with patch(
        "engram.backend.agents.config.model_router.ModelRouter.build_single",
        side_effect=[llm_v1, llm_v2],
    ), patch(
        "engram.backend.agents.leader.factory.create_agent",
        side_effect=_fake_create_agent,
    ), patch(
        "engram.backend.agents.multiagent.bootstrap.MultiAgentMetricsStore",
        side_effect=lambda *a, **kw: InMemoryMultiAgentMetricsStore(),
    ):
        runtime = bootstrap_runtime(expert_mode=False, provider="deepseek", model="m1")
        assert runtime.multiagent_config is not None
        assert runtime.multiagent_setup is not None

        # Default mode: Lead Agent does NOT mount delegate_to_subagent or <specialist_routing>
        lead_call = captured_create_calls[-1]
        assert "delegate_to_subagent" not in lead_call["tool_names"]
        assert "<specialist_routing>" not in lead_call["system_prompt"]

        # Inject an MCP tool into registry.tools and save_memory to verify filtering
        runtime.capability_registry.tools["extra_mcp"] = _tool("extra_mcp", mcp=True)
        runtime.capability_registry.tools["save_memory"] = _tool("save_memory")
        runtime.capability_registry.tools["present_files"] = _tool("present_files")

        sub_spec = runtime.multiagent_setup.specialist_registry.get("subagent")
        agent_factory = sub_spec._runtime._agent_factory

        # 1) Initial subagent factory uses llm_v1 and core-only tools (no extra_mcp/save_memory/present_files/delegate_to_*)
        agent_factory()
        sub_call_1 = captured_create_calls[-1]
        assert sub_call_1["model"] is llm_v1
        assert "extra_mcp" not in sub_call_1["tool_names"]
        assert "save_memory" not in sub_call_1["tool_names"]
        assert "present_files" not in sub_call_1["tool_names"]
        assert not any(n.startswith("delegate_to_") for n in sub_call_1["tool_names"])
        assert "<specialist_routing>" not in sub_call_1["system_prompt"]

        # 2) switch_model updates runtime_holder -> subagent factory picks up llm_v2!
        rt_switched = runtime.switch_model("deepseek", "m2")
        assert rt_switched.multiagent_config is runtime.multiagent_config
        assert rt_switched.multiagent_setup is runtime.multiagent_setup
        agent_factory()
        sub_call_2 = captured_create_calls[-1]
        assert sub_call_2["model"] is llm_v2

        # 3) switch_expert_mode(True) preserves multiagent_config/setup and mounts delegate_to_subagent on Lead
        rt_expert = rt_switched.switch_expert_mode(True)
        assert rt_expert.multiagent_config is runtime.multiagent_config
        assert rt_expert.multiagent_setup is runtime.multiagent_setup
        lead_expert_call = captured_create_calls[-1]
        assert "delegate_to_subagent" in lead_expert_call["tool_names"]
        assert "<specialist_routing>" in lead_expert_call["system_prompt"]

        # Leaf subagent still has NO delegate_to_* and NO <specialist_routing> even in expert mode
        agent_factory()
        sub_call_3 = captured_create_calls[-1]
        assert not any(n.startswith("delegate_to_") for n in sub_call_3["tool_names"])
        assert "<specialist_routing>" not in sub_call_3["system_prompt"]


def test_bootstrap_subagent_factory_picks_up_mcp_reload_when_mcp_group_enabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setenv("ENGRAM_MCP_ENABLED", "false")
    monkeypatch.setenv("ENGRAM_MEMORY_USE", "")
    monkeypatch.setenv("ENGRAM_SANDBOX_USE", "")
    monkeypatch.setenv("ENGRAM_SKILL_ENABLED", "false")
    monkeypatch.setenv("ENGRAM_MULTIAGENT_ENABLED", "true")
    monkeypatch.setenv("ENGRAM_MULTIAGENT_SPECIALISTS", "subagent")
    monkeypatch.setenv("ENGRAM_MULTIAGENT_SUBAGENT_TOOL_GROUPS", "core,mcp")
    monkeypatch.setenv("ENGRAM_LOGS_ROOT", str(tmp_path / "logs"))

    llm = FakeListChatModel(responses=["ok"])
    captured_create_calls: list[dict] = []

    def _fake_create_agent(*, model=None, tools=None, system_prompt="", **kwargs):
        captured_create_calls.append({
            "tool_names": [t.name for t in (tools or [])],
        })
        return MagicMock()

    with patch(
        "engram.backend.agents.config.model_router.ModelRouter.build_single",
        return_value=llm,
    ), patch(
        "engram.backend.agents.leader.factory.create_agent",
        side_effect=_fake_create_agent,
    ), patch(
        "engram.backend.agents.multiagent.bootstrap.MultiAgentMetricsStore",
        side_effect=lambda *a, **kw: InMemoryMultiAgentMetricsStore(),
    ):
        runtime = bootstrap_runtime(expert_mode=False, provider="deepseek", model="m1")
        sub_spec = runtime.multiagent_setup.specialist_registry.get("subagent")
        agent_factory = sub_spec._runtime._agent_factory

        # Simulate MCP manager reload
        fake_mcp_mgr = MagicMock()
        fake_mcp_mgr.get_tools.return_value = [_tool("reloaded_mcp_tool", mcp=True)]
        fake_mcp_mgr.get_audit_middleware.return_value = None
        fake_mcp_mgr.registry.get_all_metadata.return_value = {}
        runtime.mcp_manager = fake_mcp_mgr

        reloaded_rt = runtime.reload_mcp_tools(refresh=False)
        assert reloaded_rt.multiagent_config is runtime.multiagent_config
        assert reloaded_rt.multiagent_setup is runtime.multiagent_setup

        agent_factory()
        assert "reloaded_mcp_tool" in captured_create_calls[-1]["tool_names"]


def test_bootstrap_subagent_factory_mounts_pi_but_never_subagent_or_verifier(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setenv("ENGRAM_MCP_ENABLED", "false")
    monkeypatch.setenv("ENGRAM_MEMORY_USE", "")
    monkeypatch.setenv("ENGRAM_SANDBOX_USE", "")
    monkeypatch.setenv("ENGRAM_SKILL_ENABLED", "false")
    monkeypatch.setenv("ENGRAM_MULTIAGENT_ENABLED", "true")
    monkeypatch.setenv("ENGRAM_MULTIAGENT_SPECIALISTS", "subagent,pi")
    monkeypatch.setenv("ENGRAM_MULTIAGENT_SUBAGENT_TOOL_GROUPS", "core")
    monkeypatch.setenv("ENGRAM_LOGS_ROOT", str(tmp_path / "logs"))

    llm = FakeListChatModel(responses=["ok"])
    captured_create_calls: list[dict] = []

    def _fake_create_agent(*, model=None, tools=None, system_prompt="", middleware=None, **kwargs):
        captured_create_calls.append({
            "tool_names": [t.name for t in (tools or [])],
            "system_prompt": system_prompt,
            "middleware": list(middleware or []),
        })
        return MagicMock()

    fake_cred = MagicMock(
        provider="deepseek",
        api_key="sk-test",
        model="deepseek-chat",
        base_url=None,
        api="openai-completions",
        is_custom_endpoint=False,
    )

    with patch(
        "engram.backend.agents.config.model_router.ModelRouter.build_single",
        return_value=llm,
    ), patch(
        "engram.backend.agents.leader.factory.create_agent",
        side_effect=_fake_create_agent,
    ), patch(
        "engram.backend.app.bootstrap._load_sandbox_provider",
        return_value=MagicMock(),
    ), patch(
        "engram.backend.agents.multiagent.installer.pi_installer.PiInstaller.ensure_installed",
        return_value=True,
    ), patch(
        "engram.backend.agents.multiagent.credentials.pi_credential.PiCredentialProvider.get_credential",
        return_value=fake_cred,
    ), patch(
        "engram.backend.agents.multiagent.bootstrap.MultiAgentMetricsStore",
        side_effect=lambda *a, **kw: InMemoryMultiAgentMetricsStore(),
    ):
        runtime = bootstrap_runtime(expert_mode=True, provider="deepseek", model="m1")
        lead_call = captured_create_calls[-1]
        assert "delegate_to_subagent" in lead_call["tool_names"]
        assert "delegate_to_pi" in lead_call["tool_names"]
        assert "verify_subagent_outputs" in lead_call["tool_names"]

        sub_spec = runtime.multiagent_setup.specialist_registry.get("subagent")
        sub_spec._runtime._agent_factory()
        sub_call = captured_create_calls[-1]
        assert "delegate_to_pi" in sub_call["tool_names"]
        assert "delegate_to_subagent" not in sub_call["tool_names"]
        assert "verify_subagent_outputs" not in sub_call["tool_names"]
        assert "<specialist_routing>" in sub_call["system_prompt"]
        assert "delegate_to_pi" in sub_call["system_prompt"]
        assert "verify_subagent_outputs" not in sub_call["system_prompt"]
