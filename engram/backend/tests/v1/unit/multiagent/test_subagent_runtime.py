"""SubagentRuntime 单测 — leaf factory + isolated context + shared sandbox + max_steps。"""
from __future__ import annotations

import asyncio
import concurrent.futures
import threading
import time
from unittest.mock import MagicMock

import pytest
from langchain_core.messages import HumanMessage

from engram.backend.agents.multiagent.exceptions import (
    SpecialistCrashError,
    SpecialistStartupError,
    SubagentCancelledError,
    SubagentMaxStepsError,
    SubagentSpawnDepthError,
    SubagentTimeoutError,
)
from engram.backend.agents.multiagent.runtimes.subagent_runtime import (
    MAX_SUBAGENT_COUNT,
    SubagentRuntime,
    subagent_execution_context,
)
from engram.backend.agents.multiagent.types import SpecialistRequest, SubagentRequest


def _make_request(**kwargs) -> SpecialistRequest:
    defaults = dict(
        goal="research topic X",
        success_criteria="summary of findings",
        context_summary="previous research context",
        sandbox_id="sb789ghi",
        artifacts_path="/workspace",
        max_steps=10,
        timeout_seconds=300,
    )
    defaults.update(kwargs)
    return SpecialistRequest(**defaults)


def test_invoke_success():
    mock_agent = MagicMock()
    mock_agent.invoke.return_value = {
        "messages": [MagicMock(content="subagent result text")],
    }
    factory = MagicMock(return_value=mock_agent)

    rt = SubagentRuntime(agent_factory=factory)
    result = rt.invoke(_make_request())

    assert result.raw_output == "subagent result text"
    assert result.duration_seconds >= 0
    factory.assert_called_once()
    mock_agent.invoke.assert_called_once()


def test_invoke_no_factory_raises_startup():
    rt = SubagentRuntime(agent_factory=None)
    with pytest.raises(SpecialistStartupError, match="agent_factory not configured"):
        rt.invoke(_make_request())


def test_isolated_state_no_inherited_messages():
    """isolated context（INV#4）：全新 ThreadState，不继承父 messages，并把 context/criteria 写入初始 prompt。"""
    mock_agent = MagicMock()
    mock_agent.invoke.return_value = {"messages": [MagicMock(content="ok")]}

    rt = SubagentRuntime(agent_factory=lambda: mock_agent)
    request = _make_request(context_summary="ctx summary here")
    rt.invoke(request)

    state = mock_agent.invoke.call_args[0][0]
    expected_prompt = (
        "research topic X\n\n"
        "## Context Summary\nctx summary here\n\n"
        "## Success Criteria\nsummary of findings"
    )
    assert len(state["messages"]) == 1
    assert isinstance(state["messages"][0], HumanMessage)
    assert state["messages"][0].content.startswith(expected_prompt)
    assert "## Workspace Rule" in state["messages"][0].content
    assert state["research_question"] == "research topic X"
    assert state["metadata"]["context_summary"] == "ctx summary here"
    assert state["metadata"]["success_criteria"] == "summary of findings"
    assert state["metadata"]["workspace_dir"].startswith("/mnt/engram/user-data/workspace/sub-")
    assert "user_input" in state
    assert state["user_input"].startswith(expected_prompt)


def test_isolated_state_omits_empty_context_and_criteria():
    mock_agent = MagicMock()
    mock_agent.invoke.return_value = {"messages": [MagicMock(content="ok")]}

    rt = SubagentRuntime(agent_factory=lambda: mock_agent)
    request = _make_request(context_summary=None, success_criteria="")
    rt.invoke(request)

    state = mock_agent.invoke.call_args[0][0]
    assert state["user_input"].startswith("research topic X")
    assert "## Context Summary" not in state["user_input"]
    assert "## Success Criteria" not in state["user_input"]
    assert "context_summary" not in state["metadata"]
    assert "success_criteria" not in state["metadata"]


def test_shared_sandbox_id():
    """shared thread sandbox（INV#3）：复用父 sandbox_id。"""
    mock_agent = MagicMock()
    mock_agent.invoke.return_value = {"messages": [MagicMock(content="ok")]}

    rt = SubagentRuntime(agent_factory=lambda: mock_agent)
    rt.invoke(_make_request(sandbox_id="shared-sb-001"))

    state = mock_agent.invoke.call_args[0][0]
    assert state["sandbox"]["sandbox_id"] == "shared-sb-001"


def test_max_steps_sets_recursion_limit():
    """max_steps 换算成 graph 节点预算（每步 ≈25 个 middleware hook 节点）。

    回归：旧实现 ×2 只够半轮 ReAct（单轮≈20 节点），max_steps=10 的 subagent
    连第一次模型调用都跑不完就抛 SubagentMaxStepsError。
    """
    from engram.backend.agents.multiagent.runtimes.subagent_runtime import (
        _NODES_PER_STEP,
    )

    mock_agent = MagicMock()
    mock_agent.invoke.return_value = {"messages": [MagicMock(content="ok")]}

    rt = SubagentRuntime(agent_factory=lambda: mock_agent)
    rt.invoke(_make_request(max_steps=15))

    config = mock_agent.invoke.call_args[1]["config"]
    assert config["recursion_limit"] == 15 * _NODES_PER_STEP


def test_max_steps_exceeded_raises():
    from engram.backend.agents.multiagent.exceptions import (
        SubagentMaxStepsError,
    )

    mock_agent = MagicMock()
    mock_agent.invoke.side_effect = RecursionError("recursion limit exceeded")

    rt = SubagentRuntime(agent_factory=lambda: mock_agent)
    with pytest.raises(SubagentMaxStepsError) as exc_info:
        rt.invoke(_make_request(max_steps=10))

    assert exc_info.value.details.get("max_steps") == 10


def test_generic_crash_raises_specialist_crash():
    mock_agent = MagicMock()
    mock_agent.invoke.side_effect = RuntimeError("agent crashed")

    rt = SubagentRuntime(agent_factory=lambda: mock_agent)
    with pytest.raises(SpecialistCrashError):
        rt.invoke(_make_request())


def test_extract_output_from_dict_messages():
    rt = SubagentRuntime(agent_factory=lambda: MagicMock())
    result = rt._extract_output({"messages": [MagicMock(content="hello")]})
    assert result == "hello"


def test_extract_output_from_empty_messages():
    rt = SubagentRuntime(agent_factory=lambda: MagicMock())
    result = rt._extract_output({"messages": []})
    assert result == ""


def test_extract_output_from_non_dict():
    rt = SubagentRuntime(agent_factory=lambda: MagicMock())
    assert rt._extract_output("plain string") == "plain string"


def test_max_concurrent_semaphore_limits_parallelism():
    active = 0
    peak = 0
    lock = threading.Lock()

    class _SlowAgent:
        def invoke(self, state, config=None):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.08)
            with lock:
                active -= 1
            return {"messages": [MagicMock(content="ok")]}

    rt = SubagentRuntime(agent_factory=_SlowAgent, max_concurrent=2)
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futures = [
            pool.submit(rt.invoke, _make_request(sandbox_id=None, timeout_seconds=5))
            for _ in range(4)
        ]
        results = [f.result(timeout=5) for f in futures]

    assert len(results) == 4
    assert 1 <= peak <= 2


def test_parent_cancel_aborts_running_subagent_promptly():
    parent_cancel = threading.Event()
    events: list[dict] = []
    started = threading.Event()

    class _WaitAgent:
        def invoke(self, state, config=None):
            started.set()
            cancel_ev = (config or {}).get("configurable", {}).get("cancel_event")
            if cancel_ev is not None:
                cancel_ev.wait(timeout=5.0)
            return {"messages": [MagicMock(content="should not complete")]}

    rt = SubagentRuntime(agent_factory=_WaitAgent, cancel_grace_seconds=0.3)

    def _trigger_cancel():
        started.wait(timeout=2.0)
        time.sleep(0.05)
        parent_cancel.set()

    canceller = threading.Thread(target=_trigger_cancel, daemon=True)
    canceller.start()

    t0 = time.monotonic()
    with subagent_execution_context(cancel_event=parent_cancel, emit_progress=events.append):
        with pytest.raises(SubagentCancelledError) as exc_info:
            rt.invoke(_make_request(sandbox_id=None, timeout_seconds=10.0))
    elapsed = time.monotonic() - t0

    assert elapsed < 2.0
    assert exc_info.value.details.get("cancelled") is True
    assert any(ev["type"] == "subagent_start" for ev in events)
    end_events = [ev for ev in events if ev["type"] == "subagent_end"]
    assert len(end_events) == 1
    assert end_events[0]["status"] == "cancelled"


def test_parent_cancel_before_semaphore_acquire():
    parent_cancel = threading.Event()
    parent_cancel.set()
    events: list[dict] = []

    mock_agent = MagicMock()
    rt = SubagentRuntime(agent_factory=lambda: mock_agent)

    with subagent_execution_context(cancel_event=parent_cancel, emit_progress=events.append):
        with pytest.raises(SubagentCancelledError):
            rt.invoke(_make_request(sandbox_id=None, timeout_seconds=5.0))

    mock_agent.invoke.assert_not_called()
    assert len(events) == 1
    assert events[0]["type"] == "subagent_end"
    assert events[0]["status"] == "cancelled"


def test_progress_events_emitted_start_progress_end():
    events: list[dict] = []

    class _CallbackTriggerAgent:
        def invoke(self, state, config=None):
            callbacks = (config or {}).get("callbacks") or []
            for cb in callbacks:
                cb.on_chat_model_start({}, [[]])
                cb.on_tool_start({"name": "web_search"}, "query")
            return {"messages": [MagicMock(content="final summary output")]}

    rt = SubagentRuntime(agent_factory=_CallbackTriggerAgent)
    with subagent_execution_context(emit_progress=events.append):
        res = rt.invoke(_make_request(sandbox_id=None, timeout_seconds=5.0))

    assert res.raw_output == "final summary output"
    types = [ev["type"] for ev in events]
    assert types == ["subagent_start", "subagent_progress", "subagent_progress", "subagent_end"]
    assert events[0]["status"] == "running"
    assert events[0]["step"] == 0
    assert events[1]["step"] == 1
    assert events[1]["tool_name"] == "thinking"
    assert events[2]["step"] == 2
    assert events[2]["tool_name"] == "web_search"
    assert events[3]["status"] == "completed"
    assert events[3]["content"] == "final summary output"
    assert events[3]["summary_preview"] == "final summary output"


def test_progress_emitter_exception_does_not_crash_subagent():
    def _bad_emitter(_payload):
        raise RuntimeError("emitter down")

    mock_agent = MagicMock()
    mock_agent.invoke.return_value = {"messages": [MagicMock(content="ok")]}
    rt = SubagentRuntime(agent_factory=lambda: mock_agent)

    with subagent_execution_context(emit_progress=_bad_emitter):
        res = rt.invoke(_make_request(sandbox_id=None, timeout_seconds=5.0))
    assert res.raw_output == "ok"


@pytest.mark.asyncio
async def test_ainvoke_and_aspawn_concurrent_on_single_loop():
    loop_ids: list[int] = []

    class _AsyncAgent:
        async def ainvoke(self, state, config=None):
            loop_ids.append(id(asyncio.get_running_loop()))
            await asyncio.sleep(0.02)
            assert len(state["messages"]) == 1
            assert isinstance(state["messages"][0], HumanMessage)
            return {"messages": [HumanMessage(content=f"done:{state['research_question']}")]}

    rt = SubagentRuntime(agent_factory=_AsyncAgent, max_concurrent=3)
    caller_loop_id = id(asyncio.get_running_loop())

    results = await asyncio.gather(
        rt.ainvoke(_make_request(goal="topic 1", sandbox_id=None)),
        rt.ainvoke(_make_request(goal="topic 2", sandbox_id=None)),
        rt.aspawn(
            SubagentRequest(
                goal="topic 3",
                success_criteria="ok",
                context_summary=None,
                sandbox_id=None,
                artifacts_path=None,
                max_steps=5,
                timeout_seconds=10,
            )
        ),
    )

    assert results[0].raw_output == "done:topic 1"
    assert results[1].raw_output == "done:topic 2"
    assert results[2].summary == "done:topic 3"
    assert results[2].success is True
    assert loop_ids == [caller_loop_id, caller_loop_id, caller_loop_id]


@pytest.mark.asyncio
async def test_ainvoke_max_concurrent_override_clamped():
    active = 0
    peak = 0

    class _CountingAsyncAgent:
        async def ainvoke(self, state, config=None):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.05)
            active -= 1
            return {"messages": [HumanMessage(content="ok")]}

    rt = SubagentRuntime(agent_factory=_CountingAsyncAgent, max_concurrent=2)
    with subagent_execution_context(max_concurrent=10):
        results = await asyncio.gather(
            *[rt.ainvoke(_make_request(goal=f"g{i}", sandbox_id=None)) for i in range(6)]
        )

    assert len(results) == 6
    assert peak == MAX_SUBAGENT_COUNT


@pytest.mark.asyncio
async def test_ainvoke_timeout_and_parent_cancel():
    class _SlowAsyncAgent:
        async def ainvoke(self, state, config=None):
            await asyncio.sleep(5.0)
            return {"messages": [HumanMessage(content="late")]}

    rt = SubagentRuntime(agent_factory=_SlowAsyncAgent, cancel_grace_seconds=0.1)
    with pytest.raises(SubagentTimeoutError):
        await rt.ainvoke(_make_request(sandbox_id=None, timeout_seconds=0.1))

    parent_cancel = threading.Event()
    events: list[dict] = []

    async def _cancel_soon():
        await asyncio.sleep(0.05)
        parent_cancel.set()

    with subagent_execution_context(cancel_event=parent_cancel, emit_progress=events.append):
        canceller = asyncio.create_task(_cancel_soon())
        with pytest.raises(SubagentCancelledError):
            await rt.ainvoke(_make_request(sandbox_id=None, timeout_seconds=5.0))
        await canceller

    assert any(ev["type"] == "subagent_end" and ev["status"] == "cancelled" for ev in events)


@pytest.mark.asyncio
async def test_ainvoke_recursion_error_and_spawn_depth():
    class _RecursingAsyncAgent:
        async def ainvoke(self, state, config=None):
            raise RecursionError("too deep")

    rt = SubagentRuntime(agent_factory=_RecursingAsyncAgent)
    with pytest.raises(SubagentMaxStepsError):
        await rt.ainvoke(_make_request(sandbox_id=None, max_steps=7))

    rt_holder: list[SubagentRuntime] = []

    class _NestedSpawnAgent:
        async def ainvoke(self, state, config=None):
            await rt_holder[0].ainvoke(_make_request(sandbox_id=None))
            return {"messages": [HumanMessage(content="never")]}

    nested_rt = SubagentRuntime(agent_factory=_NestedSpawnAgent)
    rt_holder.append(nested_rt)
    with pytest.raises(SubagentSpawnDepthError):
        await nested_rt.ainvoke(_make_request(sandbox_id=None))


@pytest.mark.asyncio
async def test_ainvoke_executes_concurrent_subagents_in_parallel():
    """Three concurrent SubagentRuntime.ainvoke() calls must overlap rather than serialize."""
    import time as _time

    class _ConcurrentSleepAgent:
        async def ainvoke(self, state, config=None):
            await asyncio.sleep(0.18)
            return {"messages": [HumanMessage(content="parallel ok")]}

    rt = SubagentRuntime(agent_factory=_ConcurrentSleepAgent, max_concurrent=3)
    t0 = _time.monotonic()
    results = await asyncio.gather(
        rt.ainvoke(_make_request(sandbox_id=None, goal="A")),
        rt.ainvoke(_make_request(sandbox_id=None, goal="B")),
        rt.ainvoke(_make_request(sandbox_id=None, goal="C")),
    )
    elapsed = _time.monotonic() - t0
    assert len(results) == 3
    assert elapsed < 0.45, f"expected parallel execution (<0.45s), got {elapsed:.3f}s"
