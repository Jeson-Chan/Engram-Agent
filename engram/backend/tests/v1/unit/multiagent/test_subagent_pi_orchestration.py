"""Phase B unit tests: acyclic Lead -> Subagent -> Pi orchestration, guardrails, lock & write-root."""
from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.messages import HumanMessage

from engram.backend.agents.multiagent.exceptions import (
    SpecialistTimeoutError,
    SubagentCancelledError,
)
from engram.backend.agents.multiagent.mcp.specialist_mcp_server import (
    SpecialistMcpServer,
)
from engram.backend.agents.multiagent.runtimes.pi_runtime import PiRuntime
from engram.backend.agents.multiagent.runtimes.subagent_runtime import (
    SubagentRuntime,
    _cancel_event_var,
    _spawn_depth,
    _subagent_deadline_var,
    _subagent_pi_calls_var,
    _subagent_workspace_var,
    get_current_subagent_id,
    get_subagent_deadline,
    get_subagent_pi_calls,
    get_subagent_workspace,
    subagent_execution_context,
)
from engram.backend.agents.multiagent.tools import (
    MAX_PI_CALLS_PER_SUBAGENT,
    make_specialist_tool,
    make_subagent_tool,
)
from engram.backend.agents.multiagent.types import (
    SpecialistRawResult,
    SpecialistRequest,
    SubagentResult,
)
from engram.backend.agents.sandbox.exceptions import SandboxPermissionError
from engram.backend.agents.sandbox.sandbox import Sandbox


def _make_req(**kwargs) -> SpecialistRequest:
    defaults = dict(
        goal="task",
        success_criteria="ok",
        context_summary=None,
        sandbox_id=None,
        artifacts_path=None,
        timeout_seconds=120,
    )
    defaults.update(kwargs)
    return SpecialistRequest(**defaults)


def _mock_specialist(name: str = "pi"):
    s = MagicMock()
    s.name = name
    s.invoke.return_value = SpecialistRawResult(raw_output="ok", artifacts=())
    return s


def _mock_cs():
    cs = MagicMock()
    cs.summarize.return_value = "ctx"
    return cs


def _mock_rs(name: str = "pi"):
    rs = MagicMock()
    rs.summarize.return_value = MagicMock(
        success=True,
        summary="done",
        specialist_name=name,
        gap_analysis="",
        artifacts=(),
    )
    return rs


# ---------------------------------------------------------------------------
# 1. Depth gate
# ---------------------------------------------------------------------------


def test_depth_gate_allows_pi_at_depth_1_and_blocks_depth_2_and_subagent():
    pi_spec = _mock_specialist("pi")
    pi_tool = make_specialist_tool(
        "pi", pi_spec, _mock_cs(), _mock_rs("pi"), allow_from_subagent=True
    )
    codex_tool = make_specialist_tool(
        "codex", _mock_specialist("codex"), _mock_cs(), _mock_rs("codex")
    )
    sub_provider = MagicMock()
    sub_provider.spawn.return_value = SubagentResult(summary="ok", success=True)
    sub_tool = make_subagent_tool(sub_provider, _mock_cs(), _mock_rs("subagent"))

    # At depth 1: delegate_to_pi allowed, delegate_to_codex & delegate_to_subagent rejected
    tok = _spawn_depth.set(1)
    try:
        pi_res = json.loads(pi_tool.invoke({"goal": "code", "success_criteria": "tests"}))
        assert pi_res["success"] is True
        pi_spec.invoke.assert_called_once()

        codex_res = json.loads(codex_tool.invoke({"goal": "code", "success_criteria": "tests"}))
        assert codex_res["success"] is False
        assert codex_res["error"]["type"] == "SubagentSpawnDepthError"

        sub_res = json.loads(sub_tool.invoke({"goal": "nested", "success_criteria": "ok"}))
        assert sub_res["success"] is False
        assert sub_res["error"]["type"] == "SubagentSpawnDepthError"
    finally:
        _spawn_depth.reset(tok)

    # At depth 2: even allow_from_subagent=True is rejected
    tok2 = _spawn_depth.set(2)
    try:
        pi_res2 = json.loads(pi_tool.invoke({"goal": "code", "success_criteria": "tests"}))
        assert pi_res2["success"] is False
        assert pi_res2["error"]["type"] == "SubagentSpawnDepthError"
    finally:
        _spawn_depth.reset(tok2)


# ---------------------------------------------------------------------------
# 2. Budget guardrails (call cap & deadline clipping)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pi_budget_guardrails_call_cap_and_deadline_clipping():
    pi_spec = _mock_specialist("pi")
    pi_tool = make_specialist_tool(
        "pi",
        pi_spec,
        _mock_cs(),
        _mock_rs("pi"),
        timeout_seconds=600,
        allow_from_subagent=True,
    )

    tok_d = _spawn_depth.set(1)
    tok_c = _subagent_pi_calls_var.set([0])
    tok_dl = _subagent_deadline_var.set(time.monotonic() + 80.0)
    try:
        r1 = json.loads(pi_tool.invoke({"goal": "g1", "success_criteria": "s1"}))
        assert r1["success"] is True
        req1 = pi_spec.invoke.call_args_list[-1][0][0]
        # 80s remaining - 15s margin = ~65s, clamped strictly below 600
        assert 55 <= req1.timeout_seconds <= 70

        r2 = json.loads(await pi_tool.ainvoke({"goal": "g2", "success_criteria": "s2"}))
        assert r2["success"] is True
        assert get_subagent_pi_calls() == [MAX_PI_CALLS_PER_SUBAGENT]

        # 3rd call rejected by PiCallBudgetExceeded
        r3 = json.loads(pi_tool.invoke({"goal": "g3", "success_criteria": "s3"}))
        assert r3["success"] is False
        assert r3["error"]["type"] == "PiCallBudgetExceeded"
    finally:
        _subagent_deadline_var.reset(tok_dl)
        _subagent_pi_calls_var.reset(tok_c)
        _spawn_depth.reset(tok_d)

    # Deadline < 15s remaining -> SubagentDeadlineTooClose
    tok_d = _spawn_depth.set(1)
    tok_c = _subagent_pi_calls_var.set([0])
    tok_dl = _subagent_deadline_var.set(time.monotonic() + 10.0)
    try:
        r_close = json.loads(await pi_tool.ainvoke({"goal": "g4", "success_criteria": "s4"}))
        assert r_close["success"] is False
        assert r_close["error"]["type"] == "SubagentDeadlineTooClose"
        assert get_subagent_pi_calls() == [0]
    finally:
        _subagent_deadline_var.reset(tok_dl)
        _subagent_pi_calls_var.reset(tok_c)
        _spawn_depth.reset(tok_d)


# ---------------------------------------------------------------------------
# 3. Subagent ContextVars & _create_isolated_state
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_subagent_contextvars_and_workspace_isolation_sync_and_async():
    observed_sync: dict[str, object] = {}

    def _sync_agent_factory():
        agent = MagicMock()

        def _invoke(state, config=None):
            observed_sync["sub_id"] = get_current_subagent_id()
            observed_sync["ws"] = get_subagent_workspace()
            observed_sync["deadline"] = get_subagent_deadline()
            observed_sync["pi_calls"] = get_subagent_pi_calls()
            observed_sync["state"] = state
            return {"messages": [HumanMessage(content="sync ok")]}

        agent.invoke.side_effect = _invoke
        return agent

    rt = SubagentRuntime(agent_factory=_sync_agent_factory)
    res_sync = rt.invoke(
        _make_req(
            goal="build module",
            success_criteria="passes",
            sandbox_id=None,
            timeout_seconds=120,
        )
    )
    assert res_sync.raw_output == "sync ok"
    assert isinstance(observed_sync["sub_id"], str)
    assert observed_sync["sub_id"].startswith("sub-")
    assert observed_sync["ws"] == f"/mnt/engram/user-data/workspace/{observed_sync['sub_id']}"
    assert observed_sync["deadline"] is not None
    assert observed_sync["pi_calls"] == [0]
    state = observed_sync["state"]
    assert state["metadata"]["workspace_dir"] == observed_sync["ws"]
    assert "## Workspace Rule" in state["messages"][0].content
    assert observed_sync["ws"] in state["messages"][0].content

    # ContextVars must be reset after invoke
    assert get_current_subagent_id() is None
    assert get_subagent_workspace() is None
    assert get_subagent_deadline() is None
    assert get_subagent_pi_calls() is None

    observed_async: dict[str, object] = {}

    class _AsyncAgent:
        async def ainvoke(self, state, config=None):
            observed_async["sub_id"] = get_current_subagent_id()
            observed_async["ws"] = get_subagent_workspace()
            observed_async["deadline"] = get_subagent_deadline()
            observed_async["pi_calls"] = get_subagent_pi_calls()
            observed_async["state"] = state
            return {"messages": [HumanMessage(content="async ok")]}

    rt_async = SubagentRuntime(agent_factory=_AsyncAgent)
    res_async = await rt_async.ainvoke(
        _make_req(
            goal="build async",
            success_criteria="passes",
            sandbox_id=None,
            timeout_seconds=90,
        )
    )
    assert res_async.raw_output == "async ok"
    assert observed_async["ws"] == f"/mnt/engram/user-data/workspace/{observed_async['sub_id']}"
    assert observed_async["state"]["metadata"]["workspace_dir"] == observed_async["ws"]
    assert get_current_subagent_id() is None
    assert get_subagent_workspace() is None
    assert get_subagent_deadline() is None
    assert get_subagent_pi_calls() is None


# ---------------------------------------------------------------------------
# 4. Pi per-sandbox serial lock + queued progress + cancel
# ---------------------------------------------------------------------------


def test_pi_sandbox_serial_lock_queues_and_propagates_parent_subagent_id():
    first_started = threading.Event()
    release_first = threading.Event()
    active_count = 0
    max_active = 0
    count_lock = threading.Lock()
    events_first: list[dict] = []
    events_second: list[dict] = []

    def _gated_stdout(tag: str):
        with count_lock:
            nonlocal active_count, max_active
            active_count += 1
            max_active = max(max_active, active_count)
        if tag == "first":
            first_started.set()
            release_first.wait(timeout=5.0)
        yield json.dumps({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": tag}})
        yield json.dumps({"type": "agent_end", "messages": []})
        with count_lock:
            active_count -= 1

    call_idx = 0
    idx_lock = threading.Lock()

    def _fake_popen(*args, **kwargs):
        nonlocal call_idx
        with idx_lock:
            call_idx += 1
            tag = "first" if call_idx == 1 else "second"
        proc = MagicMock()
        proc.stdout = _gated_stdout(tag)
        proc.stderr = iter([])
        proc.stdin = MagicMock()
        proc.poll.return_value = 0
        proc.wait.return_value = 0
        return proc

    rt = PiRuntime()
    req = _make_req(goal="write code", success_criteria="ok", sandbox_id="sb-serial-1", timeout_seconds=10)

    def _run_one(sub_id: str, sink: list[dict]):
        tok_ws = _subagent_workspace_var.set(f"/mnt/engram/user-data/workspace/{sub_id}")
        try:
            with subagent_execution_context(emit_progress=sink.append):
                from engram.backend.agents.multiagent.runtimes.subagent_runtime import (
                    _current_subagent_id_var,
                )
                tok_id = _current_subagent_id_var.set(sub_id)
                try:
                    return rt.invoke(req)
                finally:
                    _current_subagent_id_var.reset(tok_id)
        finally:
            _subagent_workspace_var.reset(tok_ws)

    with patch("subprocess.Popen", side_effect=_fake_popen):
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_run_one, "sub-1111", events_first)
            assert first_started.wait(timeout=3.0)
            f2 = pool.submit(_run_one, "sub-2222", events_second)
            # Allow second call to hit lock contention and emit queued progress
            time.sleep(0.25)
            release_first.set()
            r1 = f1.result(timeout=5.0)
            r2 = f2.result(timeout=5.0)

    assert max_active == 1
    assert {r1.raw_output, r2.raw_output} == {"first", "second"}
    assert all(e.get("parent_subagent_id") == "sub-1111" and e.get("specialist") == "pi" for e in events_first)
    assert any(
        e.get("type") == "subagent_progress"
        and e.get("status") == "queued"
        and e.get("tool_name") == "waiting sandbox lock"
        and e.get("parent_subagent_id") == "sub-2222"
        for e in events_second
    )


def test_pi_sandbox_lock_cancelled_while_queued():
    from engram.backend.agents.multiagent.runtimes.pi_runtime import _get_sandbox_lock

    rt = PiRuntime()
    lock = _get_sandbox_lock("sb-cancel-queue")
    lock.acquire()
    cancel_ev = threading.Event()
    emitted: list[dict] = []

    def _trigger_cancel():
        time.sleep(0.15)
        cancel_ev.set()

    t = threading.Thread(target=_trigger_cancel, daemon=True)
    t.start()
    tok = _cancel_event_var.set(cancel_ev)
    try:
        with subagent_execution_context(emit_progress=emitted.append):
            with pytest.raises(SubagentCancelledError):
                rt.invoke(
                    _make_req(
                        goal="queued cancel",
                        success_criteria="ok",
                        sandbox_id="sb-cancel-queue",
                        timeout_seconds=10,
                    )
                )
    finally:
        _cancel_event_var.reset(tok)
        lock.release()

    assert any(e.get("status") == "queued" for e in emitted)
    assert any(e.get("type") == "subagent_end" and e.get("status") == "cancelled" for e in emitted)


def test_pi_sandbox_lock_timeout_while_queued():
    from engram.backend.agents.multiagent.runtimes.pi_runtime import _get_sandbox_lock

    rt = PiRuntime()
    lock = _get_sandbox_lock("sb-timeout-queue")
    lock.acquire()
    emitted: list[dict] = []
    try:
        with subagent_execution_context(emit_progress=emitted.append):
            with pytest.raises(SpecialistTimeoutError):
                rt.invoke(
                    _make_req(
                        goal="queued timeout",
                        success_criteria="ok",
                        sandbox_id="sb-timeout-queue",
                        timeout_seconds=0.2,
                    )
                )
    finally:
        lock.release()

    assert any(e.get("type") == "subagent_end" and e.get("status") == "failed" for e in emitted)


def test_pi_build_prompt_and_mcp_cmd_include_write_root_when_in_subagent():
    rt = PiRuntime()
    tok = _subagent_workspace_var.set("/mnt/engram/user-data/workspace/sub-abcd1234")
    try:
        prompt = rt._build_prompt(
            _make_req(goal="edit file", success_criteria="ok", sandbox_id="sb1")
        )
        assert "## Workspace Rule" in prompt
        assert "/mnt/engram/user-data/workspace/sub-abcd1234/" in prompt

        parts = rt._resolve_mcp_command_parts("sb1")
        assert "--write-root" in parts
        idx = parts.index("--write-root")
        assert parts[idx + 1] == "/mnt/engram/user-data/workspace/sub-abcd1234"
    finally:
        _subagent_workspace_var.reset(tok)


# ---------------------------------------------------------------------------
# 5. SpecialistMcpServer --write-root guard
# ---------------------------------------------------------------------------


def test_specialist_mcp_server_write_root_enforcement():
    sb = MagicMock(spec=Sandbox)
    sb.id = "sb-wr"
    sb.read_file.return_value = "old text"
    server = SpecialistMcpServer(sb, write_root="/mnt/engram/user-data/workspace/sub-1234")

    # Allowed inside write_root
    res_w = server.call_tool(
        "write_file",
        {"path": "/mnt/engram/user-data/workspace/sub-1234/pkg/a.py", "content": "hi"},
    )
    assert "wrote 2 chars" in res_w
    res_r = server.call_tool(
        "str_replace",
        {
            "path": "/mnt/engram/user-data/workspace/sub-1234/pkg/a.py",
            "old_str": "old",
            "new_str": "new",
        },
    )
    assert "replaced 1" in res_r

    # Reads outside write_root remain allowed
    server.call_tool("read_file", {"path": "/mnt/engram/user-data/workspace/shared.py"})

    # Writes outside write_root (root, sibling, prefix lookalike, traversal, relative) rejected
    bad_paths = [
        "/mnt/engram/user-data/workspace/shared.py",
        "/mnt/engram/user-data/workspace/sub-9999/a.py",
        "/mnt/engram/user-data/workspace/sub-12345/a.py",
        "/mnt/engram/user-data/workspace/sub-1234/../sub-9999/a.py",
        "sub-1234/a.py",
    ]
    for bad in bad_paths:
        with pytest.raises(SandboxPermissionError):
            server.call_tool("write_file", {"path": bad, "content": "x"})
        with pytest.raises(SandboxPermissionError):
            server.call_tool(
                "str_replace",
                {"path": bad, "old_str": "old", "new_str": "new"},
            )


def test_extract_sandbox_id_falls_back_to_contextvar():
    from engram.backend.agents.multiagent.tools import _extract_sandbox_id
    from engram.backend.agents.sandbox.integration.context import set_sandbox_id

    set_sandbox_id("sb-ctx-fallback")
    try:
        assert _extract_sandbox_id({}, None) == "sb-ctx-fallback"
        assert _extract_sandbox_id({"sandbox": None}, None) == "sb-ctx-fallback"
        assert _extract_sandbox_id({"sandbox": {}}, None) == "sb-ctx-fallback"
        assert (
            _extract_sandbox_id({"sandbox": {"sandbox_id": "sb-state"}}, None)
            == "sb-state"
        )
        assert (
            _extract_sandbox_id({"sandbox": {"sandbox_id": "sb-state"}}, "sb-arg")
            == "sb-arg"
        )
    finally:
        set_sandbox_id(None)

    assert _extract_sandbox_id({}, None) is None
