from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from engram.backend.agents.leader.factory import _build_middlewares
from engram.backend.agents.middlewares.round_budget_middleware import RoundBudgetMiddleware
from engram.backend.agents.reporting.markdown_reporter import (
    MarkdownReporter,
    extract_report_summary,
    synthesize_report_with_llm,
)
from engram.backend.agents.reporting.thread_report import generate_report_from_thread
from engram.backend.agents.skill.types import SkillLineage, SkillRecord
from engram.backend.app.client.gateway_client import SSEFrame, sse_frame_to_stream_event
from engram.backend.app.gateway.execution_api import _build_graph_config
from engram.backend.app.gateway.main import create_app
from engram.backend.app.services.stream_service import EngramStreamClient


def test_round_budget_middleware_tracks_emits_injects_and_short_circuits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    emitted: list[dict[str, Any]] = []
    monkeypatch.setattr("langgraph.config.get_stream_writer", lambda: emitted.append)

    mw = RoundBudgetMiddleware(default_max_rounds=2)
    rt = SimpleNamespace(context={"run_id": "r-budget", "max_loop_steps": 2})

    assert mw.before_agent({}, rt) is None

    # Round 1: under limit -> no SystemMessage
    r1 = mw.before_model({"messages": [HumanMessage(content="q")]}, rt)
    assert r1 is None
    assert emitted[-1] == {"type": "round_start", "round": 1, "max_rounds": 2}

    # Tool call allowed in round 1
    req = SimpleNamespace(tool_call={"name": "web_search", "id": "tc-1"}, runtime=rt)
    tool_res = mw.wrap_tool_call(req, lambda r: ToolMessage(content="ok", tool_call_id="tc-1"))
    assert isinstance(tool_res, ToolMessage)
    assert tool_res.content == "ok"

    # Round 2: hits max_rounds -> injects SystemMessage
    r2 = mw.before_model({"messages": []}, rt)
    assert r2 is not None
    assert isinstance(r2["messages"][0], SystemMessage)
    assert "2/2" in r2["messages"][0].content
    assert emitted[-1] == {"type": "round_start", "round": 2, "max_rounds": 2}

    # Round 3 (> max_rounds): wrap_tool_call & awrap_tool_call short-circuit
    mw.before_model({"messages": []}, rt)
    called = False

    def _never_called(_req):
        nonlocal called
        called = True
        return ToolMessage(content="ran", tool_call_id="tc-2")

    blocked = mw.wrap_tool_call(
        SimpleNamespace(tool_call={"name": "web_search", "id": "tc-2"}, runtime=rt),
        _never_called,
    )
    assert not called
    assert isinstance(blocked, ToolMessage)
    assert blocked.status == "error"
    assert "2/2" in blocked.content

    async def _never_called_async(_req):
        nonlocal called
        called = True
        return ToolMessage(content="ran", tool_call_id="tc-3")

    blocked_async = asyncio.run(
        mw.awrap_tool_call(
            SimpleNamespace(tool_call={"name": "web_search", "id": "tc-3"}, runtime=rt),
            _never_called_async,
        )
    )
    assert not called
    assert isinstance(blocked_async, ToolMessage)
    assert "2/2" in blocked_async.content


def test_factory_mounts_round_budget_middleware() -> None:
    mws = _build_middlewares(expert_mode=False, default_max_rounds=15)
    rb = [m for m in mws if isinstance(m, RoundBudgetMiddleware)]
    assert len(rb) == 1
    assert rb[0]._default_max_rounds == 15


def test_build_graph_config_sets_user_id_and_max_loop_steps() -> None:
    ctx = SimpleNamespace(
        run_id="r1",
        thread_id="t1",
        journal=None,
        output_dir="out",
        config=SimpleNamespace(
            runtime=SimpleNamespace(
                expert_mode=False,
                plan_enabled=True,
                timezone="UTC",
                max_loop_steps=20,
                graph_node_multiplier=4,
            )
        ),
    )
    cfg = _build_graph_config(
        SimpleNamespace(researcher_model_name="deepseek-chat"),
        ctx,
        expert_mode=False,
        model=None,
        user_id="alice",
        knobs={"max_loop_steps": 8},
    )
    assert cfg["configurable"]["user_id"] == "alice"
    assert cfg["configurable"]["max_loop_steps"] == 8
    assert cfg["recursion_limit"] == 32


@pytest.mark.anyio
async def test_stream_service_and_sse_frame_forward_round_fields() -> None:
    class _FakeGraph:
        async def astream(self, state, config=None, stream_mode=None):
            yield ("custom", {"type": "round_start", "round": 1, "max_rounds": 5})

    client = EngramStreamClient(graph=_FakeGraph(), config={})
    events = [ev async for ev in client.stream("hello")]
    assert events[0]["type"] == "round_start"
    assert events[0]["round"] == 1
    assert events[0]["max_rounds"] == 5

    norm = sse_frame_to_stream_event(
        SSEFrame(event="round_start", data={"round": 2, "max_rounds": 5}, event_id="r1:2")
    )
    assert norm["type"] == "round_start"
    assert norm["round"] == 2
    assert norm["max_rounds"] == 5


def test_report_llm_synthesis_truncation_and_summary_metadata(tmp_path: Path) -> None:
    long_obs = "A" * 400 + "\nsecond line"
    rep = MarkdownReporter().generate_report(
        {
            "research_question": "Topic",
            "observations": [{"content": long_obs}],
            "sources": [],
        },
        None,
    )
    obs_lines = [line for line in rep.final_report.splitlines() if line.startswith("- A")]
    assert len(obs_lines) == 1
    assert len(obs_lines[0]) <= 242  # "- " + <= 240 chars

    seen_config: dict[str, Any] = {}

    class _FakeLLM:
        def invoke(self, messages, config=None):
            seen_config.update(config or {})
            return SimpleNamespace(
                content=(
                    "# Synthesized Report\n\n"
                    "## Summary\n"
                    "- First concise finding\n"
                    "- Second concise finding\n\n"
                    "## Key Findings\n"
                    "- Detailed bullet\n\n"
                    "## Sources\n"
                    "- [Example](https://example.com)\n"
                )
            )

    synth = synthesize_report_with_llm(
        _FakeLLM(),
        {
            "research_question": "Engram test",
            "messages": [HumanMessage(content="How does it work?"), AIMessage(content="It works well.")],
            "observations": [{"content": "Observation 1"}],
            "sources": [
                {"title": "Ex", "url": "https://example.com"},
                {"title": "Ex dup", "url": "https://example.com"},
            ],
        },
    )
    assert synth is not None
    assert "internal_llm" in seen_config.get("tags", [])

    meta = extract_report_summary(synth)
    assert meta["title"] == "Synthesized Report"
    assert meta["summary_bullets"][:2] == ["First concise finding", "Second concise finding"]
    assert meta["sections"] == ["Summary", "Key Findings", "Sources"]
    assert meta["char_count"] == len(synth)
    assert meta["source_count"] == 1

    runtime = SimpleNamespace(
        leader_agent=SimpleNamespace(
            graph=SimpleNamespace(
                get_state=lambda cfg: SimpleNamespace(
                    values={"messages": [HumanMessage(content="q"), AIMessage(content="a")]}
                )
            )
        ),
        thread_id="t-rep",
        capability_registry=SimpleNamespace(
            get_model=lambda role: _FakeLLM(),
            get_reporter=lambda: MarkdownReporter(),
            get_artifact_store=lambda: SimpleNamespace(
                save_artifact=lambda **kw: SimpleNamespace(path=str(tmp_path / "report.md"))
            ),
        ),
        thread_dir=tmp_path,
        config=SimpleNamespace(reporting=SimpleNamespace(save_artifact=False)),
    )
    artifact = generate_report_from_thread(runtime, topic="Topic Override")
    assert artifact.title == "Synthesized Report"
    assert artifact.char_count > 0
    assert artifact.sections == ["Summary", "Key Findings", "Sources"]


def test_gateway_run_started_report_and_skill_info_enrichment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENGRAM_GATEWAY_DB", "memory")
    monkeypatch.delenv("ENGRAM_PG_DSN", raising=False)
    monkeypatch.delenv("ENGRAM_RUNS_PG_DSN", raising=False)

    rec = SkillRecord(
        skill_id="sk-1",
        name="deep-research",
        path=str(tmp_path / "SKILL.md"),
        content_hash="abc",
        description="Deep web synthesis",
        allowed_tools=("web_search", "read_snapshot"),
        enabled=True,
        lineage=SkillLineage(origin="BUILTIN", generation=2),
        total_selections=10,
        total_applied=8,
        total_completions=7,
        total_fallbacks=1,
    )

    class _Store:
        def list_active(self):
            return [rec]

        def get_active(self, name: str):
            return rec if name == rec.name else None

        def get(self, skill_id: str):
            return rec if skill_id == rec.skill_id else None

        def get_metrics(self, skill_id: str):
            return SimpleNamespace(
                selections=10,
                applied=8,
                completions=7,
                fallbacks=1,
                applied_rate=0.8,
                completion_rate=0.875,
                effective_rate=0.7,
                fallback_rate=0.1,
            )

        def get_judgments(self, skill_id: str, window: int = 20, **kwargs):
            return []

        def get_evolution_history(self, name: str, limit: int = 5):
            return []

    class _Graph:
        async def astream(self, state, config=None, stream_mode=None):
            yield ("custom", {"type": "round_start", "round": 1, "max_rounds": config["configurable"]["max_loop_steps"]})
            yield ("values", {"messages": [AIMessage(content="done answer")]})

        async def aget_state(self, config):
            return SimpleNamespace(
                values={
                    "research_question": "Q",
                    "final_report": "# Final Title\n\n## Overview\n- Key bullet\n",
                }
            )

    class _RunMgr:
        def create_run(self, **kw):
            return SimpleNamespace(
                run_id="run-rb-1",
                thread_id=kw["thread_id"],
                journal=None,
                events_path=tmp_path / "events.jsonl",
                output_dir=tmp_path,
                config=SimpleNamespace(
                    runtime=SimpleNamespace(
                        expert_mode=False,
                        max_loop_steps=20,
                        graph_node_multiplier=4,
                        plan_enabled=False,
                        timezone="UTC",
                    )
                ),
            )

        def mark_running(self, run_id: str):
            pass

        def mark_success(self, run_id: str, **kw):
            pass

        def mark_failed(self, run_id: str, err: str):
            pass

        def mark_cancelled(self, run_id: str, reason: str = ""):
            pass

    runtime = SimpleNamespace(
        thread_id="t-main",
        thread_dir=tmp_path,
        researcher_model_name="deepseek-chat",
        config=SimpleNamespace(
            runtime=SimpleNamespace(expert_mode=False, logs_root=str(tmp_path), max_loop_steps=20),
            reporting=SimpleNamespace(save_artifact=False),
        ),
        leader_agent=SimpleNamespace(graph=_Graph()),
        run_manager=_RunMgr(),
        skill_manager=SimpleNamespace(store=_Store(), list_skills=lambda: []),
        capability_registry=SimpleNamespace(
            get_reporter=lambda: MarkdownReporter(),
            get_artifact_store=lambda: object(),
        ),
    )

    app = create_app(runtime_factory=lambda: runtime, bind_host="127.0.0.1", auth_token="tok")
    headers = {"Authorization": "Bearer tok"}
    with TestClient(app) as tc:
        sess = tc.post("/sessions", json={"user_id": "u1", "thread_id": "t-gw"}, headers=headers).json()
        chat = tc.post(
            f"/sessions/{sess['session_id']}/chat",
            json={"message": "hi", "max_loop_steps": 9},
            headers=headers,
        )
        assert chat.status_code == 200
        assert '"max_loop_steps":9' in chat.text or '"max_loop_steps": 9' in chat.text
        assert "round_start" in chat.text

        rep = tc.post(f"/sessions/{sess['session_id']}/report", json={}, headers=headers)
        assert rep.status_code == 200
        rep_data = rep.json()
        assert rep_data["title"] == "Final Title"
        assert rep_data["summary_bullets"] == ["Key bullet"]
        assert rep_data["sections"] == ["Overview"]
        assert rep_data["char_count"] > 0
        assert rep_data["source_count"] == 0

        info_all = tc.get("/skills/info", headers=headers).json()
        item = info_all["items"][0]
        assert item["description"] == "Deep web synthesis"
        assert item["origin"] == "BUILTIN"
        assert item["enabled"] is True
        assert item["window_selections"] == 10
        assert item["applied_rate"] == 0.8
        assert item["completion_rate"] == 0.875
        assert item["fallback_rate"] == 0.1

        info_one = tc.get("/skills/deep-research/info", headers=headers).json()
        assert info_one["description"] == "Deep web synthesis"
        assert info_one["origin"] == "BUILTIN"
        assert info_one["generation"] == 2
        assert info_one["allowed_tools"] == ["web_search", "read_snapshot"]
        assert info_one["enabled"] is True
