"""Phase 3 Workstream D: /pi expert-only command, status, dispatch, and completion tests."""
from __future__ import annotations

from io import StringIO
from typing import Any
from unittest.mock import patch

from rich.console import Console

from engram.backend.agents.multiagent.installer.pi_installer import PiCliProbeResult
from engram.backend.app.cli.command_completer import completion_candidates
from engram.backend.app.cli.commands import (
    get_registry,
    handle_command,
    parse_pi_arg,
)


def _make_console() -> Console:
    return Console(file=StringIO(), width=120)


def _out(console: Console) -> str:
    return str(getattr(console.file, "getvalue")())


def test_default_mode_blocks_pi_command_and_hides_completion() -> None:
    reg = get_registry()
    spec = reg.get("/pi")
    assert spec is not None
    assert spec.expert_only is True

    default_specs = [s.name for s in reg.list_all(expert_mode=False)]
    assert "/pi" not in default_specs
    assert "/pi" not in [c.text for c in completion_candidates("/p", reg, expert_mode=False)]
    assert completion_candidates("/pi ", reg, expert_mode=False) == []

    con_default = _make_console()
    state: dict[str, Any] = {
        "mode": "default",
        "multiagent": {
            "specialists": ["subagent", "pi"],
            "pi_status": {"installed": True, "version": "1.5.2", "executable": "/usr/bin/pi"},
        },
    }
    handle_command("/pi fix test", con_default, None, state, None)
    assert "pending_dispatch" not in state
    assert "/expert" in _out(con_default)


def test_parse_pi_arg() -> None:
    assert parse_pi_arg("") == {"action": "status"}
    assert parse_pi_arg("install") == {"action": "dispatch", "query": "install"}
    assert parse_pi_arg("  INSTALL ") == {"action": "dispatch", "query": "INSTALL"}
    assert parse_pi_arg("refactor auth.py") == {
        "action": "dispatch",
        "query": "refactor auth.py",
    }


def test_pi_status_shows_gateway_authoritative_state() -> None:
    con = _make_console()
    state: dict[str, Any] = {
        "mode": "expert",
        "multiagent": {
            "specialists": ["subagent", "pi"],
            "pi_status": {
                "installed": True,
                "executable": "/usr/local/bin/pi",
                "version": "1.5.2",
            },
        },
    }
    handle_command("/pi", con, None, state, None)

    out = _out(con)
    assert "1.5.2" in out
    assert "/usr/local/bin/pi" in out
    assert "/pi <" in out


def test_pi_install_not_special_cased_and_unavailable_prints_hint() -> None:
    con = _make_console()
    state: dict[str, Any] = {
        "mode": "expert",
        "multiagent": {
            "specialists": ["subagent"],
            "pi_status": {"installed": False, "reason": "pi_cli_not_installed"},
        },
    }
    handle_command("/pi install", con, None, state, None, is_remote_gateway=True)
    assert "pending_pi_install" not in state
    assert "pending_dispatch" not in state
    out = _out(con)
    assert "Ctrl+B" in out
    assert "/pi install" not in out


def test_pi_dispatch_relies_on_gateway_not_local_probe() -> None:
    missing_probe = PiCliProbeResult(
        installed=False,
        executable=None,
        version=None,
        npm_available=False,
        npm_path=None,
    )

    # Gateway specialist missing -> hint only, no pending_dispatch
    con_unavail = _make_console()
    state_unavail: dict[str, Any] = {
        "mode": "expert",
        "multiagent": {"specialists": ["subagent"], "pi_status": {"installed": False}},
    }
    handle_command("/pi write unit tests", con_unavail, None, state_unavail, None)
    assert "pending_dispatch" not in state_unavail
    out = _out(con_unavail)
    assert "Ctrl+B" in out

    # Gateway has pi enabled even if client machine has no local pi -> dispatches!
    con_gw_ok = _make_console()
    state_gw_ok: dict[str, Any] = {
        "mode": "expert",
        "multiagent": {
            "specialists": ["subagent", "pi"],
            "pi_status": {"installed": True, "version": "1.5.2", "executable": "/usr/local/bin/pi"},
        },
    }
    with patch(
        "engram.backend.agents.multiagent.installer.pi_installer.PiInstaller.probe_pi_cli",
        return_value=missing_probe,
    ):
        handle_command("/pi write unit tests", con_gw_ok, None, state_gw_ok, None)
    assert state_gw_ok["pending_dispatch"] == {
        "query": "write unit tests",
        "specialist_override": "pi",
    }

    # Available via gateway status refresh when state.multiagent empty
    class _Gw:
        def status(self) -> dict[str, Any]:
            return {
                "multiagent": {
                    "specialists": ["subagent", "pi"],
                    "pi_status": {"installed": True, "version": "1.5.2"},
                }
            }

    state_gw: dict[str, Any] = {"mode": "expert", "multiagent": {}}
    handle_command("/pi inspect repo", _make_console(), None, state_gw, _Gw())
    assert state_gw["pending_dispatch"] == {
        "query": "inspect repo",
        "specialist_override": "pi",
    }


def test_pi_command_completions() -> None:
    reg = get_registry()
    cands = completion_candidates("/pi ", reg, expert_mode=True)
    assert [c.text for c in cands] == ["<task>"]
    assert cands[0].insertable is False
    assert all(c.text != "install" for c in cands)
    sub_cands = completion_candidates("/subagent ", reg, expert_mode=True)
    assert [c.text for c in sub_cands] == ["auto", "<n>"]

    assert completion_candidates("/pi ", reg, expert_mode=False) == []
    assert completion_candidates("/subagent ", reg, expert_mode=False) == []
    assert completion_candidates("/pi ins", reg, expert_mode=True) == []
    assert completion_candidates("/pi task ", reg, expert_mode=True) == []


def test_pi_dispatch_does_not_leak_subagent_policy_in_tui_or_cli() -> None:
    """Running /pi in expert mode must NOT forward subagent_policy into subagent_dispatch."""
    import asyncio
    from io import StringIO

    from engram.backend.app.cli.main import _run_chat_async
    from engram.backend.app.client.gateway_client import SSEFrame
    from engram.backend.app.tui.app import ConversationInput, EngramTUI

    captured_payloads: list[dict[str, Any]] = []

    class _SyncGw:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def status(self) -> dict[str, Any]:
            return {
                "model": "m",
                "provider": "p",
                "mode": "expert",
                "tools": [],
                "multiagent": {
                    "specialists": ["subagent", "pi"],
                    "pi_status": {"installed": True, "version": "1.5.2"},
                },
            }

        def sessions(self, user_id: str | None = None) -> list[dict[str, Any]]:
            return []

        def close(self) -> None:
            return None

    class _AsyncGw:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        async def status(self) -> dict[str, Any]:
            return _SyncGw().status()

        async def create_session(self, **kwargs: Any) -> dict[str, Any]:
            return {"session_id": "s1", "thread_id": "t1"}

        async def stream_execution(self, session_id: str, **kwargs: Any):
            captured_payloads.append(dict(kwargs))
            yield SSEFrame(event="answer", data={"content": "pi ok"})
            yield SSEFrame(event="done", data={})

        async def aclose(self) -> None:
            return None

    async def check_tui() -> None:
        app = EngramTUI(gateway_client=_SyncGw(), async_gateway_client=_AsyncGw())
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.1)
            app._enter_conversation_mode()
            app.cli_state["mode"] = "expert"
            app.cli_state["subagent_policy"] = 3
            app.cli_state["multiagent"] = _SyncGw().status()["multiagent"]
            conv_inp = app.query_one("#conv-input", ConversationInput)
            await app.on_conversation_input_submitted(
                ConversationInput.Submitted(conv_inp, "/pi fix auth")
            )
            await pilot.pause(0.15)
        assert captured_payloads
        assert captured_payloads[-1]["specialist_override"] == "pi"
        assert captured_payloads[-1]["subagent_dispatch"] is None

    asyncio.run(check_tui())

    captured_payloads.clear()

    async def check_cli() -> None:
        inputs = iter(["/expert", "/subagent 4", "/pi fix cli", "/exit"])

        async def _next_line() -> str:
            return next(inputs)

        rc = await _run_chat_async(
            gateway_url="http://127.0.0.1:1",
            gateway_token=None,
            provider=None,
            model=None,
            client_factory=_SyncGw,
            async_client_factory=_AsyncGw,
            input_fn=_next_line,
            console=Console(file=StringIO(), width=120, force_terminal=False),
        )
        assert rc == 0
        assert captured_payloads
        assert captured_payloads[-1]["specialist_override"] == "pi"
        assert captured_payloads[-1]["subagent_dispatch"] is None

    asyncio.run(check_cli())


def test_default_mode_lead_agent_mounts_delegate_to_pi_and_routing(monkeypatch: Any) -> None:
    """Default mode (expert_mode=False) still mounts delegate_to_pi and routing guidance when Pi exists."""
    from unittest.mock import MagicMock

    from langchain_core.language_models.fake_chat_models import FakeListChatModel
    from langchain_core.tools import BaseTool

    from engram.backend.agents.capabilities.registry import CapabilityRegistry
    from engram.backend.agents.leader.factory import make_lead_agent
    from engram.backend.agents.multiagent.registry import SpecialistRegistry
    from engram.backend.agents.multiagent.specialists.pi_specialist import PiSpecialist
    from engram.backend.agents.reporting.markdown_reporter import MarkdownReporter

    class _StubTool(BaseTool):
        name: str = "dummy_tool"
        description: str = "dummy"

        def _run(self, q: str = "") -> str:
            return q

    class _StubDelegatePi(BaseTool):
        name: str = "delegate_to_pi"
        description: str = "delegate coding task to Pi"

        def _run(self, goal: str = "") -> str:
            return "ok"

    class _StubDelegateSubagent(BaseTool):
        name: str = "delegate_to_subagent"
        description: str = "delegate research task to subagent"

        def _run(self, goal: str = "") -> str:
            return "ok"

    spec_reg = SpecialistRegistry()
    spec_reg.register(PiSpecialist())

    cap_reg = CapabilityRegistry(
        models={"researcher": FakeListChatModel(responses=["ok"])},
        tools={"web_search_mcp": _StubTool()},
        reporter=MarkdownReporter(),
        artifact_store=object(),
        specialist_registry=spec_reg,
    )

    captured: list[dict[str, Any]] = []

    def _fake_create_agent(*, tools=None, system_prompt="", **kwargs):
        captured.append({
            "tool_names": [t.name for t in (tools or [])],
            "system_prompt": system_prompt,
        })
        return MagicMock()

    monkeypatch.setattr("engram.backend.agents.leader.factory.create_agent", _fake_create_agent)

    make_lead_agent(
        expert_mode=False,
        capability_registry=cap_reg,
        specialist_tools=[_StubDelegateSubagent(), _StubDelegatePi()],
    )
    assert "delegate_to_pi" in captured[-1]["tool_names"]
    assert "delegate_to_subagent" not in captured[-1]["tool_names"]
    assert "<specialist_routing>" in captured[-1]["system_prompt"]
    assert "delegate_to_pi" in captured[-1]["system_prompt"]


def test_gateway_direct_pi_dispatch_passes_artifacts_path() -> None:
    """_run_direct_pi_dispatch passes artifacts_path=None cleanly and re-acquires stale sandbox_id."""
    import asyncio
    from types import SimpleNamespace

    from engram.backend.agents.multiagent.registry import SpecialistRegistry
    from engram.backend.agents.multiagent.types import (
        SpecialistCapabilities,
        SpecialistCapability,
        SpecialistRawResult,
    )
    from engram.backend.agents.sandbox.integration.context import (
        get_sandbox_id,
        set_sandbox_id,
    )
    from engram.backend.app.gateway.execution_api import _run_direct_pi_dispatch

    captured_requests: list[Any] = []

    class _FakePiSpecialist:
        @property
        def name(self) -> str:
            return "pi"

        @property
        def capabilities(self) -> SpecialistCapabilities:
            return SpecialistCapabilities(capabilities=(SpecialistCapability.CODING,))

        def invoke(self, request: Any) -> SpecialistRawResult:
            captured_requests.append(request)
            return SpecialistRawResult(
                raw_output="pi executed cleanly",
                artifacts=(),
                exit_code=0,
            )

    class _FakeProvider:
        def get(self, sandbox_id: str) -> Any:
            return None  # simulate stale sandbox_id absent after restart

        def acquire(self, thread_id: str) -> str:
            return "sb-fresh-1"

    class _FakeGraph:
        async def aupdate_state(self, cfg: dict[str, Any], values: dict[str, Any]) -> None:
            return None

    class _FakeBuffer:
        def __init__(self) -> None:
            self.events: list[tuple[str, Any]] = []

        def append(self, ev_type: str, data: Any) -> None:
            self.events.append((ev_type, data))

    spec_reg = SpecialistRegistry()
    spec_reg.register(_FakePiSpecialist())
    req_runtime = SimpleNamespace(
        multiagent_setup=SimpleNamespace(specialist_registry=spec_reg),
        multiagent_config=SimpleNamespace(timeout_seconds=60, max_steps=10),
        capability_registry=SimpleNamespace(sandbox_provider=_FakeProvider()),
    )
    active = SimpleNamespace(buffer=_FakeBuffer())

    set_sandbox_id("sb-stale-old")
    try:
        answer = asyncio.run(
            _run_direct_pi_dispatch(
                req_runtime=req_runtime,
                graph=_FakeGraph(),
                graph_cfg={"configurable": {"thread_id": "t1"}},
                thread_id="t1",
                prompt="write a helper",
                active=active,
            )
        )
    finally:
        set_sandbox_id(None)

    assert "pi executed cleanly" in answer
    assert len(captured_requests) == 1
    assert captured_requests[0].goal == "write a helper"
    assert captured_requests[0].artifacts_path is None
    assert captured_requests[0].sandbox_id == "sb-fresh-1"
    assert any(ev == "sandbox_update" and data.get("content") == "sb-fresh-1" for ev, data in active.buffer.events)
    assert get_sandbox_id() is None
