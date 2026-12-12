"""Phase 2 regression tests: HTTP MCP Bridge, empty-artifact summarizers, lightweight subagent, and dispatch directives."""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import HumanMessage
from langchain_core.tools import BaseTool

from engram.backend.agents.capabilities.registry import CapabilityRegistry
from engram.backend.agents.leader.factory import make_subagent_agent
from engram.backend.agents.multiagent.mcp.http_mcp_bridge import SpecialistMcpHttpBridge
from engram.backend.agents.multiagent.middleware import OrchestrationMiddleware
from engram.backend.agents.multiagent.summarizers.result.pi_result_summarizer import (
    PiResultSummarizer,
)
from engram.backend.agents.multiagent.summarizers.result.self_copy_result_summarizer import (
    SelfCopyResultSummarizer,
)
from engram.backend.agents.sandbox.local.local_sandbox_provider import LocalSandboxProvider
from engram.backend.agents.sandbox.types import PathMapping


class _DummyTool(BaseTool):
    name: str = "read_file"
    description: str = "dummy"

    def _run(self, path: str = "") -> str:
        return "ok"


def test_self_copy_and_pi_summarizers_succeed_without_artifacts() -> None:
    sub_res = SelfCopyResultSummarizer().summarize("Completed analysis", [], "analyze", "done")
    assert sub_res.success is True

    pi_res = PiResultSummarizer().summarize(
        "## What You Did\n- Inspected files\n\n## Success\n- yes\n\n## Gaps\n- none\n",
        [],
        "inspect",
        "done",
    )
    assert pi_res.success is True


def test_make_subagent_agent_is_lightweight_and_non_owning() -> None:
    reg = CapabilityRegistry(
        models={"researcher": FakeListChatModel(responses=["ok"])},
        tools={"read_file": _DummyTool()},
        reporter=MagicMock(),
        artifact_store=MagicMock(),
    )
    provider = MagicMock()
    captured: list[dict] = []

    def _fake_create_agent(*, middleware=None, **kwargs):
        captured.append({"middleware": list(middleware or [])})
        return MagicMock()

    with patch("engram.backend.agents.leader.factory.create_agent", side_effect=_fake_create_agent):
        make_subagent_agent(capability_registry=reg, sandbox_provider=provider)

    mws = captured[0]["middleware"]
    mw_names = {type(m).__name__ for m in mws}
    assert "SandboxMiddleware" in mw_names
    assert "TodoMiddleware" not in mw_names
    assert "ReflectionMiddleware" not in mw_names
    assert "ReportMiddleware" not in mw_names
    sb_mw = next(m for m in mws if type(m).__name__ == "SandboxMiddleware")
    assert sb_mw._owns_sandbox is False


def test_http_mcp_bridge_executes_tools_and_enforces_auth_and_write_root(tmp_path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    provider = LocalSandboxProvider(
        path_mappings=[PathMapping("/mnt/engram/user-data/workspace", str(ws))]
    )
    sid = provider.acquire("t-http")
    bridge = SpecialistMcpHttpBridge(provider)
    try:
        url = bridge.url
        # Unauthorized request rejected with 401
        bad_req = urllib.request.Request(
            url,
            data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            urllib.request.urlopen(bad_req, timeout=5)
            raise AssertionError("expected 401")
        except urllib.error.HTTPError as err:
            assert err.code == 401

        def _rpc(method: str, params: dict) -> dict:
            req = urllib.request.Request(
                url,
                data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {bridge.token}",
                    "X-Engram-Sandbox-Id": sid,
                    "X-Engram-Write-Root": "/mnt/engram/user-data/workspace/sub-1",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                return json.loads(resp.read().decode("utf-8"))

        write_ok = _rpc(
            "tools/call",
            {
                "name": "write_file",
                "arguments": {
                    "path": "/mnt/engram/user-data/workspace/sub-1/hello.txt",
                    "content": "hi bridge",
                },
            },
        )
        assert write_ok["result"]["isError"] is False
        assert (ws / "sub-1" / "hello.txt").read_text(encoding="utf-8") == "hi bridge"

        write_blocked = _rpc(
            "tools/call",
            {
                "name": "write_file",
                "arguments": {
                    "path": "/mnt/engram/user-data/workspace/outside.txt",
                    "content": "blocked",
                },
            },
        )
        assert write_blocked["result"]["isError"] is True
        assert "outside allowed subagent workspace" in write_blocked["result"]["content"][0]["text"]
    finally:
        bridge.shutdown()


def test_orchestration_middleware_enforces_first_turn_tool_choice_and_remaining_count() -> None:
    mw = OrchestrationMiddleware()
    cfg = {
        "run_id": "run-tc-1",
        "subagent_dispatch": {"mode": "count", "count": 3, "explicit": True},
    }
    req = MagicMock()
    req.messages = [HumanMessage(content="compare options")]
    req.tools = [_DummyTool(name="delegate_to_subagent")]
    req.tool_choice = None
    req.runtime = SimpleNamespace(config={"configurable": cfg})
    captured: list[dict] = []

    def _override(**kwargs):
        captured.append(kwargs)
        cloned = MagicMock()
        cloned.messages = kwargs.get("messages", req.messages)
        cloned.tool_choice = kwargs.get("tool_choice")
        cloned.runtime = req.runtime
        return cloned

    req.override.side_effect = _override
    mw.wrap_model_call(req, lambda r: MagicMock())
    assert captured[0]["tool_choice"] == "required"

    # Simulate 1 delegation done -> remaining=2 in directive
    mw._record_delegation(req.runtime, "subagent")
    directive = mw._build_dispatch_directive(req.runtime)
    assert directive is not None
    assert "remaining: 2" in directive
    assert "2" in directive and "PARALLEL" in directive
