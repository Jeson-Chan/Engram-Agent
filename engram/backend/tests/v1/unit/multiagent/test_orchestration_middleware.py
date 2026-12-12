"""OrchestrationMiddleware 单测 — 拦截 delegate_to_* + 打点 + 写 state + passthrough + error。"""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.messages import HumanMessage, ToolMessage
from langgraph.types import Command

from engram.backend.agents.multiagent.middleware import OrchestrationMiddleware


def _make_request(tool_name="delegate_to_codex", state=None):
    req = MagicMock()
    req.tool_call = {"name": tool_name, "id": "call-1", "args": {}}
    req.state = state or {"messages": [], "sandbox": {"sandbox_id": "sb1"}}
    return req


def _success_result(specialist="codex"):
    return ToolMessage(
        content=json.dumps({
            "success": True,
            "summary": "done",
            "specialist": specialist,
            "artifacts": [{"path": "/a.py", "type": "code"}],
        }),
        tool_call_id="call-1",
    )


def _failure_result():
    return ToolMessage(
        content=json.dumps({
            "success": False,
            "error": {"type": "SpecialistTimeoutError", "message": "timeout"},
        }),
        tool_call_id="call-1",
    )


# ---------------------------------------------------------------------------
# 拦截 delegate_to_*
# ---------------------------------------------------------------------------


def test_intercepts_delegate_tool():
    mw = OrchestrationMiddleware()
    handler = MagicMock(return_value=_success_result())
    req = _make_request("delegate_to_codex")

    mw.wrap_tool_call(req, handler)

    handler.assert_called_once()


def test_passthrough_non_delegate_tool():
    mw = OrchestrationMiddleware()
    handler = MagicMock(return_value=_success_result())
    req = _make_request("web_search")

    mw.wrap_tool_call(req, handler)

    handler.assert_called_once()
    # Should return the raw result, not a Command
    result = mw.wrap_tool_call(req, handler)
    assert result == handler.return_value


def test_passthrough_bash_tool():
    mw = OrchestrationMiddleware()
    handler = MagicMock(return_value=_success_result())
    req = _make_request("bash")

    result = mw.wrap_tool_call(req, handler)

    assert result == handler.return_value


# ---------------------------------------------------------------------------
# 打点四计数器
# ---------------------------------------------------------------------------


def test_records_selection_and_invoked_before_handler():
    metrics = MagicMock()
    mw = OrchestrationMiddleware(metrics_store=metrics)
    handler = MagicMock(return_value=_success_result())

    mw.wrap_tool_call(_make_request("delegate_to_codex"), handler)

    metrics.record_selection.assert_called_once_with("codex")
    metrics.record_invoked.assert_called_once_with("codex")


def test_records_completion_on_success():
    metrics = MagicMock()
    mw = OrchestrationMiddleware(metrics_store=metrics)
    handler = MagicMock(return_value=_success_result())

    mw.wrap_tool_call(_make_request("delegate_to_codex"), handler)

    metrics.record_completion.assert_called_once_with("codex")
    metrics.record_fallback.assert_not_called()


def test_records_fallback_on_failure():
    metrics = MagicMock()
    mw = OrchestrationMiddleware(metrics_store=metrics)
    handler = MagicMock(return_value=_failure_result())

    mw.wrap_tool_call(_make_request("delegate_to_codex"), handler)

    metrics.record_fallback.assert_called_once_with("codex")
    metrics.record_completion.assert_not_called()


def test_records_fallback_on_exception():
    metrics = MagicMock()
    mw = OrchestrationMiddleware(metrics_store=metrics)
    handler = MagicMock(side_effect=RuntimeError("crash"))

    mw.wrap_tool_call(_make_request("delegate_to_codex"), handler)

    metrics.record_fallback.assert_called_once_with("codex")


def test_no_metrics_store_no_crash():
    mw = OrchestrationMiddleware(metrics_store=None)
    handler = MagicMock(return_value=_success_result())

    result = mw.wrap_tool_call(_make_request("delegate_to_codex"), handler)

    assert isinstance(result, Command)


# ---------------------------------------------------------------------------
# 写 ThreadState.orchestration
# ---------------------------------------------------------------------------


def test_writes_orchestration_state_on_success():
    mw = OrchestrationMiddleware()
    handler = MagicMock(return_value=_success_result())

    result = mw.wrap_tool_call(_make_request("delegate_to_codex"), handler)

    assert isinstance(result, Command)
    orch = result.update.get("orchestration")
    assert orch is not None
    assert "codex" in orch["active_specialists"]
    assert len(orch["specialist_artifacts"]) == 1
    assert orch["specialist_artifacts"][0].path == "/a.py"


def test_writes_orchestration_state_on_exception():
    mw = OrchestrationMiddleware()
    handler = MagicMock(side_effect=RuntimeError("crash"))

    result = mw.wrap_tool_call(_make_request("delegate_to_codex"), handler)

    assert isinstance(result, Command)
    orch = result.update.get("orchestration")
    assert "codex" in orch["active_specialists"]


def test_returns_command_with_messages():
    mw = OrchestrationMiddleware()
    handler = MagicMock(return_value=_success_result())

    result = mw.wrap_tool_call(_make_request("delegate_to_codex"), handler)

    assert isinstance(result, Command)
    assert "messages" in result.update
    assert "orchestration" in result.update


# ---------------------------------------------------------------------------
# specialist 失败转 error ToolMessage（pairing 完整性）
# ---------------------------------------------------------------------------


def test_exception_returns_error_tool_message():
    mw = OrchestrationMiddleware()
    handler = MagicMock(side_effect=RuntimeError("specialist crashed"))

    result = mw.wrap_tool_call(_make_request("delegate_to_codex"), handler)

    assert isinstance(result, Command)
    msg = result.update["messages"][0]
    assert isinstance(msg, ToolMessage)
    assert msg.status == "error"
    assert msg.tool_call_id == "call-1"
    data = json.loads(msg.content)
    assert data["success"] is False
    assert "error" in data


def test_exception_error_json_has_suggestion():
    mw = OrchestrationMiddleware()
    handler = MagicMock(side_effect=RuntimeError("crash"))

    result = mw.wrap_tool_call(_make_request("delegate_to_codex"), handler)

    msg = result.update["messages"][0]
    data = json.loads(msg.content)
    assert "suggestion" in data


# ---------------------------------------------------------------------------
# set_current_state before handler
# ---------------------------------------------------------------------------


def test_sets_current_state_before_handler():
    from engram.backend.agents.multiagent.tools import get_current_state

    mw = OrchestrationMiddleware()
    captured_state = {}

    def capturing_handler(request):
        captured_state["state"] = get_current_state()
        return _success_result()

    state = {"messages": ["msg"], "sandbox": {"sandbox_id": "sb-test"}}
    mw.wrap_tool_call(_make_request("delegate_to_codex", state=state), capturing_handler)

    assert captured_state["state"] == state


# ---------------------------------------------------------------------------
# extract specialist name
# ---------------------------------------------------------------------------


def test_extract_specialist_name_codex():
    mw = OrchestrationMiddleware()
    assert mw._extract_specialist_name("delegate_to_codex") == "codex"


def test_extract_specialist_name_subagent():
    mw = OrchestrationMiddleware()
    assert mw._extract_specialist_name("delegate_to_subagent") == "subagent"


def test_extract_specialist_name_claude():
    mw = OrchestrationMiddleware()
    assert mw._extract_specialist_name("delegate_to_claude") == "claude"


# ---------------------------------------------------------------------------
# wrap_model_call / awrap_model_call directive injection
# ---------------------------------------------------------------------------


def _make_model_request(messages=None, configurable=None, *, tools=None):
    req = MagicMock()
    req.messages = list(messages or [HumanMessage(content="research question")])
    req.runtime = SimpleNamespace(config={"configurable": dict(configurable or {})})
    req.tools = list(tools) if tools is not None else [SimpleNamespace(name="delegate_to_subagent")]
    req.tool_choice = None

    def _override(**kwargs):
        cloned = MagicMock()
        cloned.messages = kwargs.get("messages", req.messages)
        cloned.runtime = req.runtime
        cloned.tools = req.tools
        cloned.tool_choice = kwargs.get("tool_choice", req.tool_choice)
        return cloned

    req.override.side_effect = _override
    return req


def test_tool_choice_enables_parallel_calls_for_multi_subagent():
    """count > 1 and auto(explicit=True) must use tool_choice='required' so parallel tool calls work."""
    mw = OrchestrationMiddleware()
    captured_reqs: list = []

    def handler(req):
        captured_reqs.append(req)
        return MagicMock()

    # count == 3 -> tool_choice="required", NOT named delegate_to_subagent
    cfg3 = {"run_id": "run-p3", "subagent_dispatch": {"mode": "count", "count": 3, "explicit": True}}
    mw.wrap_model_call(_make_model_request(configurable=cfg3), handler)
    assert captured_reqs[-1].tool_choice == "required"

    # auto explicit -> tool_choice="required"
    cfg_auto = {"run_id": "run-pa", "subagent_dispatch": {"mode": "auto", "count": None, "explicit": True}}
    mw.wrap_model_call(_make_model_request(configurable=cfg_auto), handler)
    assert captured_reqs[-1].tool_choice == "required"

    # count == 1 -> named delegate_to_subagent is fine
    cfg1 = {"run_id": "run-p1", "subagent_dispatch": {"mode": "count", "count": 1, "explicit": True}}
    mw.wrap_model_call(_make_model_request(configurable=cfg1), handler)
    assert captured_reqs[-1].tool_choice == "delegate_to_subagent"


def test_wrap_model_call_injects_count_directive_and_stops_when_reached():
    mw = OrchestrationMiddleware()
    cfg = {
        "run_id": "run-count-1",
        "subagent_dispatch": {"mode": "count", "count": 2, "explicit": True},
    }
    captured = []

    def model_handler(req):
        captured.append(req.messages)
        return MagicMock()

    mw.wrap_model_call(_make_model_request(configurable=cfg), model_handler)
    assert len(captured) == 1
    assert any(
        isinstance(m, HumanMessage)
        and m.additional_kwargs.get("hide_from_ui") is True
        and "<dispatch_directive>" in str(m.content)
        and "2" in str(m.content)
        for m in captured[0]
    )

    # Record 2 subagent delegations for this run_id
    for idx in range(2):
        tool_req = _make_request("delegate_to_subagent")
        tool_req.runtime = SimpleNamespace(config={"configurable": cfg})
        mw.wrap_tool_call(tool_req, MagicMock(return_value=_success_result("subagent")))

    captured.clear()
    mw.wrap_model_call(_make_model_request(configurable=cfg), model_handler)
    assert len(captured) == 1
    assert not any("<dispatch_directive>" in str(m.content) for m in captured[0])


@pytest.mark.asyncio
async def test_awrap_model_call_injects_auto_and_pi_directives_and_stops():
    mw = OrchestrationMiddleware()
    auto_cfg = {
        "run_id": "run-auto-1",
        "subagent_dispatch": {"mode": "auto", "count": None, "explicit": True},
    }
    captured = []

    async def async_handler(req):
        captured.append(req.messages)
        return MagicMock()

    await mw.awrap_model_call(_make_model_request(configurable=auto_cfg), async_handler)
    assert any("<dispatch_directive>" in str(m.content) and "delegate_to_subagent" in str(m.content) for m in captured[0])

    tool_req = _make_request("delegate_to_subagent")
    tool_req.runtime = SimpleNamespace(config={"configurable": auto_cfg})
    await mw.awrap_tool_call(tool_req, AsyncMock(return_value=_success_result("subagent")))

    captured.clear()
    await mw.awrap_model_call(_make_model_request(configurable=auto_cfg), async_handler)
    assert not any("<dispatch_directive>" in str(m.content) for m in captured[0])

    # Test specialist_override == "pi"
    pi_cfg = {"run_id": "run-pi-1", "specialist_override": "pi"}
    captured.clear()
    await mw.awrap_model_call(_make_model_request(configurable=pi_cfg), async_handler)
    assert any("delegate_to_pi" in str(m.content) for m in captured[0])

    pi_tool_req = _make_request("delegate_to_pi")
    pi_tool_req.runtime = SimpleNamespace(config={"configurable": pi_cfg})
    await mw.awrap_tool_call(pi_tool_req, AsyncMock(return_value=_success_result("pi")))

    captured.clear()
    await mw.awrap_model_call(_make_model_request(configurable=pi_cfg), async_handler)
    assert not any("<dispatch_directive>" in str(m.content) for m in captured[0])


def test_verify_subagent_outputs_sets_current_state_and_passthrough_sync():
    from engram.backend.agents.multiagent.tools import (
        get_current_state,
        set_current_state,
    )

    metrics = MagicMock()
    mw = OrchestrationMiddleware(metrics_store=metrics)
    captured_state = {}
    raw_msg = ToolMessage(content='{"passed": true}', tool_call_id="call-1")

    def capturing_handler(request):
        captured_state["state"] = get_current_state()
        return raw_msg

    state = {"messages": ["msg"], "sandbox": {"sandbox_id": "sb-verify-sync"}}
    set_current_state({})
    try:
        result = mw.wrap_tool_call(
            _make_request("verify_subagent_outputs", state=state),
            capturing_handler,
        )
    finally:
        set_current_state({})

    assert captured_state["state"] == state
    assert result is raw_msg
    metrics.record_selection.assert_not_called()
    metrics.record_invoked.assert_not_called()
    metrics.record_completion.assert_not_called()
    metrics.record_fallback.assert_not_called()


@pytest.mark.asyncio
async def test_verify_subagent_outputs_sets_current_state_and_passthrough_async():
    from engram.backend.agents.multiagent.tools import (
        get_current_state,
        set_current_state,
    )

    metrics = MagicMock()
    mw = OrchestrationMiddleware(metrics_store=metrics)
    captured_state = {}
    raw_msg = ToolMessage(content='{"passed": true}', tool_call_id="call-1")

    async def capturing_handler(request):
        captured_state["state"] = get_current_state()
        return raw_msg

    state = {"messages": ["msg"], "sandbox": {"sandbox_id": "sb-verify-async"}}
    set_current_state({})
    try:
        result = await mw.awrap_tool_call(
            _make_request("verify_subagent_outputs", state=state),
            capturing_handler,
        )
    finally:
        set_current_state({})

    assert captured_state["state"] == state
    assert result is raw_msg
    metrics.record_selection.assert_not_called()
    metrics.record_invoked.assert_not_called()
    metrics.record_completion.assert_not_called()
    metrics.record_fallback.assert_not_called()
