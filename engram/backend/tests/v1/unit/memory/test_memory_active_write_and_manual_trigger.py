from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import fakeredis
import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage

from engram.backend.agents.agent_tools.builtin.save_memory import make_save_memory_tool
from engram.backend.agents.leader.factory import _build_middlewares, make_lead_agent
from engram.backend.agents.leader.prompts import apply_prompt_template
from engram.backend.agents.memory.adapters.redis_store import RedisMemoryStore
from engram.backend.agents.memory.adapters.tiered_store import TieredMemoryStore
from engram.backend.agents.memory.config import MemoryConfig, get_memory_config, set_memory_config
from engram.backend.agents.memory.schema import MemoryTrace, MemoryType
from engram.backend.agents.memory.strategies.default.manager import DefaultMemoryManager
from engram.backend.agents.memory.worker import MemoryTask, MemoryWorker
from engram.backend.agents.middlewares.memory_consolidation_middleware import (
    MemoryConsolidationMiddleware,
)
from engram.backend.app.client.gateway_client import AsyncGatewayClient, GatewayClient
from engram.backend.app.gateway.main import create_app


class _FakeCold:
    def __init__(self) -> None:
        self._traces: dict[str, MemoryTrace] = {}

    def add(self, trace: MemoryTrace) -> None:
        self._traces[trace.id] = trace

    def get(self, trace_id: str) -> MemoryTrace | None:
        return self._traces.get(trace_id)

    def update(self, trace: MemoryTrace) -> None:
        self._traces[trace.id] = trace

    def batch_update(self, traces: list[MemoryTrace]) -> None:
        for trace in traces:
            self._traces[trace.id] = trace

    def remove(self, trace_id: str) -> None:
        self._traces.pop(trace_id, None)

    def list_all(self) -> list[MemoryTrace]:
        return list(self._traces.values())

    def list_by_type(self, memory_type: MemoryType) -> list[MemoryTrace]:
        return [t for t in self._traces.values() if t.type == memory_type]


def _make_tiered_provider():
    hot = RedisMemoryStore(fakeredis.FakeStrictRedis(decode_responses=True))
    cold = _FakeCold()
    store = TieredMemoryStore(hot, cold)
    manager = DefaultMemoryManager(store)

    class _Provider:
        def store(self):
            return store

        def manager(self):
            return manager

    return _Provider(), store, manager


def test_save_memory_tool_encodes_with_clamped_importance_and_defaults() -> None:
    provider, store, _ = _make_tiered_provider()
    tool = make_save_memory_tool(provider)
    assert tool.name == "save_memory"

    res = tool.invoke({
        "content": "  User prefers dark mode and concise answers.  ",
        "memory_type": "semantic",
        "importance": 1.8,
    })
    assert "Saved semantic memory" in res
    traces = store.list_all()
    assert len(traces) == 1
    trace = traces[0]
    assert trace.content == "User prefers dark mode and concise answers."
    assert trace.type == MemoryType.SEMANTIC
    assert trace.importance == 1.0
    assert trace.source == "agent:unknown"
    assert trace.metadata == {"user_id": "default-user", "thread_id": "unknown"}


def test_save_memory_tool_reads_langgraph_configurable_and_guards_blank(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, store, _ = _make_tiered_provider()
    tool = make_save_memory_tool(provider)

    blank_res = tool.invoke({"content": "   "})
    assert "Skipped" in blank_res
    assert store.list_all() == []

    monkeypatch.setattr(
        "langgraph.config.get_config",
        lambda: {"configurable": {"user_id": "alice", "thread_id": "thread-42"}},
    )
    res = tool.invoke({
        "content": "Remember pytest fixture pattern",
        "memory_type": "procedural",
        "importance": -0.5,
    })
    assert "Saved procedural memory" in res
    trace = store.list_all()[0]
    assert trace.importance == 0.0
    assert trace.source == "agent:thread-42"
    assert trace.metadata == {"user_id": "alice", "thread_id": "thread-42"}


def test_save_memory_mounted_in_both_modes_and_prompt_guidance() -> None:
    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    from engram.backend.agents.capabilities.registry import CapabilityRegistry
    from engram.backend.agents.reporting.markdown_reporter import MarkdownReporter

    provider, _, _ = _make_tiered_provider()
    reg = CapabilityRegistry(
        models={"researcher": FakeListChatModel(responses=["ok"])},
        tools={},
        reporter=MarkdownReporter(),
        artifact_store=object(),
        memory_provider=provider,
    )
    for expert in (False, True):
        agent = make_lead_agent(
            expert_mode=expert,
            capability_registry=reg,
            memory_provider=provider,
        )
        assert agent.graph is not None

    prompt_off = apply_prompt_template(expert_mode=False, memory_enabled=False)
    prompt_on = apply_prompt_template(expert_mode=False, memory_enabled=True)
    assert "save_memory" not in prompt_off
    assert "save_memory" in prompt_on


@pytest.mark.anyio
async def test_consolidation_middleware_excludes_injected_skips_tool_calls_and_dedups() -> None:
    worker = MagicMock()
    mw = MemoryConsolidationMiddleware(worker)
    assert mw._n == 3

    # System-injected HumanMessages must not count toward user_turn_count
    msgs_with_injected = [
        HumanMessage(name="memory_recall", content="recalled"),
        HumanMessage(name="loop_detection", content="loop"),
        HumanMessage(name="tool_failure_summary", content="fail"),
        HumanMessage(name="round_budget", content="budget"),
        HumanMessage(content="real turn 1"),
        AIMessage(content="ok"),
        HumanMessage(content="real turn 2"),
        AIMessage(content="ok"),
    ]
    await mw.aafter_model({"messages": msgs_with_injected, "thread_id": "t1"}, MagicMock())
    worker.submit.assert_not_called()

    # Intermediate tool-call AIMessage must be skipped
    msgs_tool_call = msgs_with_injected + [
        HumanMessage(content="real turn 3"),
        AIMessage(content="", tool_calls=[{"name": "web_search", "args": {}, "id": "tc1"}]),
    ]
    await mw.aafter_model({"messages": msgs_tool_call, "thread_id": "t1"}, MagicMock())
    worker.submit.assert_not_called()

    # Final AIMessage triggers once and deduplicates on repeat
    msgs_final = msgs_with_injected + [
        HumanMessage(content="real turn 3"),
        AIMessage(content="final answer"),
    ]
    await mw.aafter_model({"messages": msgs_final, "thread_id": "t1"}, MagicMock())
    await mw.aafter_model({"messages": msgs_final, "thread_id": "t1"}, MagicMock())
    worker.submit.assert_called_once()
    assert worker.submit.call_args[0][0].turn_count == 3


def test_factory_skips_consolidation_middleware_when_phase2_disabled() -> None:
    worker = MagicMock()
    mws_disabled = _build_middlewares(
        expert_mode=False,
        memory_worker=worker,
        memory_config=MemoryConfig(use="default", phase2={"enabled": False, "trigger_every_n_turns": 3}),
    )
    assert not any(isinstance(m, MemoryConsolidationMiddleware) for m in mws_disabled)

    mws_enabled = _build_middlewares(
        expert_mode=False,
        memory_worker=worker,
        memory_config=MemoryConfig(use="default", phase2={"enabled": True, "trigger_every_n_turns": 3}),
    )
    assert any(isinstance(m, MemoryConsolidationMiddleware) for m in mws_enabled)

    mws_none = _build_middlewares(expert_mode=False, memory_worker=worker, memory_config=None)
    assert any(isinstance(m, MemoryConsolidationMiddleware) for m in mws_none)


def test_worker_extract_json_payload_and_consolidate_now() -> None:
    orig_cfg = get_memory_config()
    set_memory_config(MemoryConfig(use="default", phase2={"enabled": True, "trigger_every_n_turns": 10}))
    try:
        _, store, manager = _make_tiered_provider()
        manager.encode("Existing fact one", MemoryType.EPISODIC, metadata={"user_id": "alice"})

        llm = MagicMock()
        llm.invoke.side_effect = [
            SimpleNamespace(
                content='Here is what I extracted:\n```json\n[{"content": "Alice uses NeoVim", "type": "episodic", "importance": 0.9}]\n```'
            ),
            SimpleNamespace(content="Consolidated Alice preferences"),
        ]
        worker = MemoryWorker(manager, llm)
        task = MemoryTask(
            thread_id="t-manual",
            messages=[HumanMessage(content="I use NeoVim"), AIMessage(content="Noted!")],
            turn_count=1,
            user_id="alice",
        )
        res = worker.consolidate_now(task, force=True)
        assert res["encoded_count"] == 1
        assert len(res["encoded_ids"]) == 1
        assert res["consolidated"] == 2
        semantic = [t for t in store.list_all() if t.type == MemoryType.SEMANTIC]
        assert len(semantic) == 1
        assert "Consolidated Alice preferences" in semantic[0].content
    finally:
        set_memory_config(orig_cfg)


def test_gateway_manual_memory_endpoints_and_clients(
    tmp_path: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENGRAM_GATEWAY_DB", "memory")
    monkeypatch.delenv("ENGRAM_PG_DSN", raising=False)
    monkeypatch.delenv("ENGRAM_RUNS_PG_DSN", raising=False)

    provider, store, _ = _make_tiered_provider()
    llm = MagicMock()
    llm.invoke.side_effect = [
        SimpleNamespace(
            content='```json\n[{"content": "Session fact A", "type": "episodic", "importance": 0.8}]\n```'
        ),
        SimpleNamespace(content="Merged Alice facts"),
    ]

    class _FakeGraph:
        async def aget_state(self, cfg):
            assert cfg["configurable"]["thread_id"] == "thread-alice"
            return SimpleNamespace(
                values={"messages": [HumanMessage(content="Remember I prefer Python"), AIMessage(content="Got it")]}
            )

    runtime = SimpleNamespace(
        capability_registry=SimpleNamespace(
            memory_provider=provider,
            get_model=lambda role: llm,
        ),
        leader_agent=SimpleNamespace(graph=_FakeGraph()),
        run_manager=SimpleNamespace(),
        researcher_model_name="fake",
    )
    app = create_app(runtime_factory=lambda: runtime, bind_host="127.0.0.1", auth_token="tok")
    headers = {"Authorization": "Bearer tok"}

    with TestClient(app) as tc:
        assert tc.post("/memory/traces", json={"content": "   "}, headers=headers).status_code == 400

        r1 = tc.post(
            "/memory/traces",
            json={
                "content": "Alice likes espresso",
                "type": "episodic",
                "importance": 0.85,
                "user_id": "alice",
                "thread_id": "thread-alice",
            },
            headers=headers,
        )
        assert r1.status_code == 200
        assert r1.json()["content"] == "Alice likes espresso"
        assert r1.json()["type"] == "episodic"

        sess = tc.post(
            "/sessions",
            json={"user_id": "alice", "thread_id": "thread-alice"},
            headers=headers,
        ).json()

        r_missing = tc.post(
            "/memory/consolidate",
            json={"session_id": "no-such-session"},
            headers=headers,
        )
        assert r_missing.status_code == 404

        r_con = tc.post(
            "/memory/consolidate",
            json={"session_id": sess["session_id"], "force": True},
            headers=headers,
        )
        assert r_con.status_code == 200
        body = r_con.json()
        assert body["encoded_count"] == 1
        assert body["consolidated"] == 2
        assert body["cooled_count"] >= 2
        assert body["stats"]["consolidation"] == 1
        assert body["stats"]["cold"] >= 2

        gw = GatewayClient("http://testserver", token="tok", client=tc)
        created = gw.create_memory_trace(content="Manual via client", user_id="bob")
        assert created["content"] == "Manual via client"
        con_bob = gw.consolidate_memory(user_id="bob", force=True)
        assert con_bob["consolidated"] == 0
        assert con_bob["cooled_count"] == 0
        assert len(store.list_all()) >= 2

        # Cooling triggers on POST /memory/consolidate even when 0 consolidation merges happen
        orig_cfg = get_memory_config()
        set_memory_config(MemoryConfig(use="default", hot_max_entries=1, hot_min_strength=0.35))
        try:
            extra = gw.create_memory_trace(content="Second bob trace triggers overflow cooling", user_id="bob")
            assert extra["content"] == "Second bob trace triggers overflow cooling"
            con_cool = gw.consolidate_memory(user_id="bob", force=False)
            assert con_cool["consolidated"] == 0
            assert con_cool["cooled_count"] >= 1
        finally:
            set_memory_config(orig_cfg)

    async def _check_async() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers=headers,
        ) as raw_async:
            agw = AsyncGatewayClient("http://testserver", token="tok", client=raw_async)
            res = await agw.create_memory_trace(content="Async client trace", user_id="bob")
            assert res["content"] == "Async client trace"
            con = await agw.consolidate_memory(user_id="bob", force=True)
            assert "stats" in con

    import asyncio

    asyncio.run(_check_async())
