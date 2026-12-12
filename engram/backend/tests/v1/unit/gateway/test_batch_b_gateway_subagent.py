"""Batch B tests: SSE heartbeat, subagent events, cancel propagation & status/doctor."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from engram.backend.agents.multiagent.config import MultiAgentConfig
from engram.backend.agents.multiagent.exceptions import SubagentCancelledError
from engram.backend.agents.multiagent.registry import SpecialistRegistry
from engram.backend.agents.multiagent.runtimes.subagent_runtime import SubagentRuntime
from engram.backend.agents.multiagent.types import SpecialistRequest
from engram.backend.app.client.gateway_client import (
    AsyncGatewayClient,
    SSEFrame,
    _iter_sse_frames,
    sse_frame_to_stream_event,
)
from engram.backend.app.gateway.main import create_app
from engram.backend.app.gateway.stream_buffer import (
    DEFAULT_SSE_HEARTBEAT_SECONDS,
    RunStreamBuffer,
)


@pytest.mark.asyncio
async def test_stream_buffer_heartbeat_emits_keepalive_without_bumping_seq() -> None:
    assert DEFAULT_SSE_HEARTBEAT_SECONDS == 15.0
    buf = RunStreamBuffer("run-hb-1")
    buf.append("run_started", {"ok": True})
    assert buf.latest_seq == 1

    received: list[str] = []

    async def _consume() -> None:
        async for chunk in buf.subscribe(after_seq=0, heartbeat_interval=0.05):
            received.append(chunk)

    consumer = asyncio.create_task(_consume())
    await asyncio.sleep(0.14)
    assert buf.latest_seq == 1
    assert received[0].startswith("id: run-hb-1:1\nevent: run_started\n")
    assert ": keepalive\n\n" in received[1:]

    buf.append("answer", {"content": "hello"})
    await asyncio.sleep(0.02)
    assert buf.latest_seq == 2
    buf.close()
    await asyncio.wait_for(consumer, timeout=1.0)

    # Sequence numbers remain strictly monotonic (1 -> 2) with no seq consumed by keepalive
    data_frames = [chunk for chunk in received if chunk.startswith("id: ")]
    assert len(data_frames) == 2
    assert data_frames[0].startswith("id: run-hb-1:1\n")
    assert data_frames[1].startswith("id: run-hb-1:2\n")


def test_sse_frame_to_stream_event_subagent_mapping_and_keepalive_ignored() -> None:
    raw_lines = [
        ": keepalive",
        "",
        "id: run-1:1",
        "event: subagent_start",
        'data: {"subagent_id": "sub-1", "goal": "check docs", "status": "running", "step": 0, "duration_seconds": 0.0}',
        "",
        ": keepalive",
        "",
        "id: run-1:2",
        "event: subagent_progress",
        'data: {"subagent_id": "sub-1", "goal": "check docs", "status": "running", "step": 1, "tool_name": "web_search", "duration_seconds": 0.12}',
        "",
        "id: run-1:3",
        "event: subagent_end",
        'data: {"subagent_id": "sub-1", "goal": "check docs", "status": "completed", "step": 1, "duration_seconds": 0.55, "content": "full summary", "summary_preview": "full summary"}',
        "",
    ]
    frames = list(_iter_sse_frames(iter(raw_lines)))
    assert [f.event for f in frames] == ["subagent_start", "subagent_progress", "subagent_end"]

    start_ev = sse_frame_to_stream_event(frames[0])
    assert start_ev["type"] == "subagent_start"
    assert start_ev["subagent_id"] == "sub-1"
    assert start_ev["goal"] == "check docs"
    assert start_ev["status"] == "running"
    assert start_ev["step"] == 0
    assert start_ev["duration_seconds"] == 0.0
    assert start_ev["tool_result"] is None

    prog_ev = sse_frame_to_stream_event(frames[1])
    assert prog_ev["type"] == "subagent_progress"
    assert prog_ev["tool_name"] == "web_search"
    assert prog_ev["step"] == 1
    assert prog_ev["duration_seconds"] == 0.12

    end_ev = sse_frame_to_stream_event(frames[2])
    assert end_ev["type"] == "subagent_end"
    assert end_ev["content"] == "full summary"
    assert end_ev["tool_result"] == "full summary"
    assert end_ev["status"] == "completed"
    assert end_ev["duration_seconds"] == 0.55

    # Preview fallback when content is missing
    preview_only = sse_frame_to_stream_event(
        SSEFrame(
            event="subagent_end",
            data={"subagent_id": "sub-2", "summary_preview": "short preview", "status": "failed"},
        )
    )
    assert preview_only["content"] == "short preview"
    assert preview_only["tool_result"] is None


@pytest.mark.asyncio
async def test_async_gateway_client_skips_keepalive_comments() -> None:
    sse_body = (
        ": keepalive\n\n"
        'id: r1:1\nevent: subagent_start\ndata: {"subagent_id": "sub-9", "goal": "g", "status": "running", "step": 0}\n\n'
        ": keepalive\n\n"
        'id: r1:2\nevent: done\ndata: {"final_report": "ok"}\n\n'
    )

    async def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream", "X-Run-Id": "r1"},
            content=sse_body.encode("utf-8"),
        )

    async_http = httpx.AsyncClient(
        base_url="http://testserver",
        transport=httpx.MockTransport(_handler),
    )
    frames: list[SSEFrame] = []
    async with AsyncGatewayClient("http://testserver", client=async_http) as gw:
        async for frame in gw.stream_chat("sess-1", message="hi"):
            frames.append(frame)

    assert [f.event for f in frames] == ["subagent_start", "done"]
    assert frames[0].data["subagent_id"] == "sub-9"


def _make_run_manager(tmp_path: Path):
    class _RunManager:
        def create_run(self, **kwargs):
            return SimpleNamespace(
                run_id=kwargs.get("run_id") or "run-subagent-test",
                thread_id=kwargs["thread_id"],
                journal=None,
                events_path=tmp_path / "events.jsonl",
                output_dir=tmp_path,
                config=SimpleNamespace(runtime=SimpleNamespace(max_loop_steps=10)),
            )

        def mark_running(self, run_id: str) -> None:
            pass

        def mark_success(self, run_id: str, **kwargs) -> None:
            pass

        def mark_failed(self, run_id: str, error: str) -> None:
            pass

        def mark_cancelled(self, run_id: str, reason: str = "") -> None:
            pass

    return _RunManager()


def test_execution_api_emits_subagent_events_across_to_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ENGRAM_GATEWAY_DB", "memory")
    monkeypatch.setenv("ENGRAM_CHECKPOINT_SQLITE_PATH", ":memory:")
    monkeypatch.delenv("ENGRAM_PG_DSN", raising=False)
    monkeypatch.delenv("ENGRAM_CHECKPOINT_DSN", raising=False)
    monkeypatch.delenv("ENGRAM_RUNS_PG_DSN", raising=False)

    class _FakeSubAgent:
        def invoke(self, state: dict[str, Any], config: dict[str, Any] | None = None) -> dict[str, Any]:
            for cb in (config or {}).get("callbacks", []):
                cb.on_tool_start({"name": "ddg_search"})
            return {"messages": [SimpleNamespace(content="subagent result body")]}

    sub_runtime = SubagentRuntime(agent_factory=lambda: _FakeSubAgent())

    class _Graph:
        async def astream(self, *_args, **_kwargs):
            raw = await asyncio.to_thread(
                sub_runtime.invoke,
                SpecialistRequest(
                    goal="verify contextvars propagation",
                    success_criteria="returns result",
                    context_summary="",
                    sandbox_id=None,
                    artifacts_path=None,
                    max_steps=4,
                    timeout_seconds=10.0,
                ),
            )
            yield ("values", {"messages": [SimpleNamespace(content=raw.raw_output)]})

    runtime = SimpleNamespace(
        run_manager=_make_run_manager(tmp_path),
        researcher_model_name="deepseek-chat",
        config=SimpleNamespace(runtime=SimpleNamespace(expert_mode=True, logs_root=str(tmp_path))),
        leader_agent=SimpleNamespace(graph=_Graph()),
    )

    app = create_app(runtime_factory=lambda: runtime)
    with TestClient(app) as client:
        sess = client.post("/sessions", json={}).json()
        resp = client.post(
            f"/sessions/{sess['session_id']}/research",
            json={"message": "run subagent"},
        )

    assert resp.status_code == 200
    frames = list(_iter_sse_frames(iter(resp.text.splitlines())))
    event_types = [f.event for f in frames]
    assert "subagent_start" in event_types
    assert "subagent_progress" in event_types
    assert "subagent_end" in event_types
    assert event_types[-1] == "done"

    progress_frame = next(f for f in frames if f.event == "subagent_progress")
    assert progress_frame.data["tool_name"] == "ddg_search"
    assert progress_frame.data["step"] == 1
    end_frame = next(f for f in frames if f.event == "subagent_end")
    assert end_frame.data["status"] == "completed"
    assert end_frame.data["content"] == "subagent result body"


@pytest.mark.asyncio
async def test_cancel_endpoint_propagates_thread_cancel_event_to_subagent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ENGRAM_GATEWAY_DB", "memory")
    monkeypatch.setenv("ENGRAM_CHECKPOINT_SQLITE_PATH", ":memory:")
    monkeypatch.delenv("ENGRAM_PG_DSN", raising=False)
    monkeypatch.delenv("ENGRAM_CHECKPOINT_DSN", raising=False)
    monkeypatch.delenv("ENGRAM_RUNS_PG_DSN", raising=False)

    subagent_started = threading.Event()
    subagent_cancelled = threading.Event()
    captured_exc: list[BaseException] = []

    class _BlockingSubAgent:
        def invoke(self, state: dict[str, Any], config: dict[str, Any] | None = None) -> dict[str, Any]:
            subagent_started.set()
            cancel_ev = (config or {}).get("configurable", {}).get("cancel_event")
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if cancel_ev is not None and cancel_ev.is_set():
                    break
                time.sleep(0.02)
            for cb in (config or {}).get("callbacks", []):
                cb.on_llm_start()
            return {"messages": [SimpleNamespace(content="should not complete")]}

    sub_runtime = SubagentRuntime(
        agent_factory=lambda: _BlockingSubAgent(),
        cancel_grace_seconds=0.1,
    )

    class _Graph:
        async def astream(self, *_args, **_kwargs):
            def _call() -> Any:
                try:
                    return sub_runtime.invoke(
                        SpecialistRequest(
                            goal="long subagent task",
                            success_criteria="cancel cleanly",
                            context_summary="",
                            sandbox_id=None,
                            artifacts_path=None,
                            max_steps=4,
                            timeout_seconds=10.0,
                        )
                    )
                except SubagentCancelledError as exc:
                    captured_exc.append(exc)
                    subagent_cancelled.set()
                    raise

            await asyncio.to_thread(_call)
            yield ("values", {"messages": []})

    runtime = SimpleNamespace(
        run_manager=_make_run_manager(tmp_path),
        researcher_model_name="deepseek-chat",
        config=SimpleNamespace(runtime=SimpleNamespace(expert_mode=True, logs_root=str(tmp_path))),
        leader_agent=SimpleNamespace(graph=_Graph()),
    )

    app = create_app(runtime_factory=lambda: runtime)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            sess = (await client.post("/sessions", json={})).json()
            sid = sess["session_id"]

            async def _consume_stream() -> list[str]:
                lines: list[str] = []
                async with client.stream(
                    "POST",
                    f"/sessions/{sid}/research",
                    json={"message": "start and cancel"},
                ) as resp:
                    assert resp.status_code == 200
                    async for line in resp.aiter_lines():
                        lines.append(line)
                return lines

            stream_task = asyncio.create_task(_consume_stream())

            # Wait until SubagentRuntime worker thread actually starts running
            for _ in range(100):
                if subagent_started.is_set():
                    break
                await asyncio.sleep(0.02)
            assert subagent_started.is_set(), "subagent worker never started"

            active = app.state.execution_registry.get_active_for_session(sid)
            assert active is not None
            assert not active.thread_cancel_event.is_set()

            cancel_resp = await client.post(f"/sessions/{sid}/cancel")
            assert cancel_resp.status_code == 200
            cancel_body = cancel_resp.json()
            assert cancel_body["cancelled"] is True
            assert cancel_body["status"] == "cancelled"
            assert active.thread_cancel_event.is_set()

            # Verify thread_cancel_event penetrated into SubagentRuntime
            for _ in range(100):
                if subagent_cancelled.is_set():
                    break
                await asyncio.sleep(0.02)
            assert subagent_cancelled.is_set(), "thread_cancel_event did not cancel SubagentRuntime"
            assert captured_exc and isinstance(captured_exc[0], SubagentCancelledError)

            stream_lines = await asyncio.wait_for(stream_task, timeout=2.0)
            frames = list(_iter_sse_frames(iter(stream_lines)))
            assert any(f.event == "cancelled" for f in frames)


def test_status_returns_multiagent_metadata_and_specialist_tools() -> None:
    reg = SpecialistRegistry()
    reg.register(SimpleNamespace(name="subagent", capabilities=SimpleNamespace(has=lambda _: True)))

    ma_cfg = MultiAgentConfig(
        enabled=True,
        specialists_use=("subagent",),
        max_concurrent=4,
        subagent_tool_groups=("core", "mcp"),
    )
    ma_setup = SimpleNamespace(
        specialist_registry=reg,
        specialist_tools=(SimpleNamespace(name="delegate_to_subagent"),),
    )
    runtime = SimpleNamespace(
        researcher_model_name="deepseek-chat",
        config=SimpleNamespace(
            runtime=SimpleNamespace(expert_mode=True, logs_root="."),
            sandbox=SimpleNamespace(use="", timeout=60),
        ),
        capability_registry=SimpleNamespace(
            tools={"web_search": SimpleNamespace(name="web_search")},
        ),
        multiagent_config=ma_cfg,
        multiagent_setup=ma_setup,
    )

    app = create_app(runtime_factory=lambda: runtime)
    with TestClient(app) as client:
        resp = client.get("/status")

    assert resp.status_code == 200
    body = resp.json()
    assert body["multiagent"]["enabled"] is True
    assert body["multiagent"]["specialists"] == ["subagent"]
    assert body["multiagent"]["max_concurrent"] == 4
    assert body["multiagent"]["subagent_tool_groups"] == ["core", "mcp"]
    assert body["multiagent"]["expert_only"] is False
    assert isinstance(body["multiagent"].get("pi_status"), dict)
    tool_names = [t["name"] for t in body["tools"]]
    assert "delegate_to_subagent" in tool_names
    assert tool_names.count("delegate_to_subagent") == 1
    assert json.dumps(body)
