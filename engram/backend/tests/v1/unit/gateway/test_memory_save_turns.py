"""Unit tests for POST /memory/save-turns and GatewayClient.save_memory_turns."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import fakeredis
import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage

from engram.backend.agents.memory.adapters.redis_store import RedisMemoryStore
from engram.backend.agents.memory.adapters.tiered_store import TieredMemoryStore
from engram.backend.agents.memory.schema import MemoryTrace, MemoryType
from engram.backend.agents.memory.strategies.default.manager import DefaultMemoryManager
from engram.backend.app.client.gateway_client import AsyncGatewayClient, GatewayClient
from engram.backend.app.gateway.main import create_app
from engram.backend.app.tui.cockpit import GatewayClient as CockpitGatewayClient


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


class _SimpleProvider:
    def __init__(self, store: TieredMemoryStore) -> None:
        self._store = store
        self._manager = DefaultMemoryManager(store)

    def store(self) -> TieredMemoryStore:
        return self._store

    def manager(self) -> DefaultMemoryManager:
        return self._manager


def _make_app(
    *,
    messages: list[object] | None = None,
    llm: object | None = None,
    memory_configured: bool = True,
):
    hot = RedisMemoryStore(fakeredis.FakeStrictRedis(decode_responses=True))
    store = TieredMemoryStore(hot, _FakeCold())
    provider = _SimpleProvider(store) if memory_configured else None

    class _Graph:
        async def aget_state(self, cfg):
            return SimpleNamespace(values={"messages": list(messages or [])})

    runtime = SimpleNamespace(
        capability_registry=SimpleNamespace(
            memory_provider=provider,
            get_model=lambda _role: llm,
        ),
        leader_agent=SimpleNamespace(graph=_Graph()),
        run_manager=SimpleNamespace(),
        researcher_model_name="fake",
    )
    app = create_app(runtime_factory=lambda: runtime, bind_host="127.0.0.1", auth_token="tok")
    return app, store


def test_save_turns_extracts_real_turns_and_filters_injected_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENGRAM_GATEWAY_DB", "memory")
    monkeypatch.delenv("ENGRAM_PG_DSN", raising=False)
    monkeypatch.delenv("ENGRAM_RUNS_PG_DSN", raising=False)

    captured_prompts: list[str] = []
    llm = MagicMock()

    def _invoke(prompt: str):
        captured_prompts.append(prompt)
        return SimpleNamespace(
            content='[{"content": "User wants concise answers", "type": "episodic", "importance": 0.85}]'
        )

    llm.invoke.side_effect = _invoke

    messages = [
        HumanMessage(content="turn1 question"),
        AIMessage(content="turn1 answer"),
        HumanMessage(content="injected recall", name="memory_recall"),
        HumanMessage(content="turn2 question"),
        HumanMessage(content="injected loop", name="loop_detection"),
        AIMessage(content="turn2 answer"),
    ]
    app, store = _make_app(messages=messages, llm=llm)
    headers = {"Authorization": "Bearer tok"}

    with TestClient(app) as tc:
        sess = tc.post("/sessions", json={"user_id": "alice", "thread_id": "t-1"}, headers=headers).json()

        resp = tc.post(
            "/memory/save-turns",
            json={"session_id": sess["session_id"], "turns": 1},
            headers=headers,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["saved_count"] == 1
        assert len(body["saved_ids"]) == 1
        assert body["turns_scanned"] == 1
        assert body["stats"]["total"] == 1
        assert "turn2 question" in captured_prompts[0]
        assert "turn1 question" not in captured_prompts[0]
        traces = store.list_all()
        assert len(traces) == 1
        assert traces[0].metadata["user_id"] == "alice"
        assert traces[0].metadata["thread_id"] == "t-1"


def test_save_turns_guaranteed_fallback_without_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENGRAM_GATEWAY_DB", "memory")
    monkeypatch.delenv("ENGRAM_PG_DSN", raising=False)
    monkeypatch.delenv("ENGRAM_RUNS_PG_DSN", raising=False)

    messages = [
        HumanMessage(content="What is my preferred editor?"),
        AIMessage(content="You prefer Neovim with Lua config."),
    ]
    app, store = _make_app(messages=messages, llm=None)
    headers = {"Authorization": "Bearer tok"}

    with TestClient(app) as tc:
        sess = tc.post("/sessions", json={"user_id": "bob", "thread_id": "t-fb"}, headers=headers).json()
        gw = GatewayClient("http://testserver", token="tok", client=tc)
        res = gw.save_memory_turns(sess["session_id"], turns=1, user_id="bob")
        assert res["saved_count"] == 1
        assert len(res["saved_ids"]) == 1
        assert res["turns_scanned"] == 1
        trace = store.get(res["saved_ids"][0])
        assert trace is not None
        assert trace.source == "manual_turns:t-fb"
        assert "Neovim" in trace.content

        cockpit_gw = CockpitGatewayClient("http://testserver", token="tok", core_client=gw)
        res2 = cockpit_gw.save_memory_turns(sess["session_id"], turns=1, user_id="bob")
        assert res2 is not None and res2["saved_count"] == 1


def test_save_turns_empty_404_503_and_async_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENGRAM_GATEWAY_DB", "memory")
    monkeypatch.delenv("ENGRAM_PG_DSN", raising=False)
    monkeypatch.delenv("ENGRAM_RUNS_PG_DSN", raising=False)

    app_no_mem, _ = _make_app(memory_configured=False)
    headers = {"Authorization": "Bearer tok"}
    with TestClient(app_no_mem) as tc:
        assert tc.post(
            "/memory/save-turns",
            json={"session_id": "s1", "turns": 1},
            headers=headers,
        ).status_code == 503

    app_empty, _ = _make_app(messages=[AIMessage(content="AI only reply")], llm=None)
    with TestClient(app_empty) as tc:
        assert tc.post(
            "/memory/save-turns",
            json={"session_id": "missing", "turns": 1},
            headers=headers,
        ).status_code == 404
        sess = tc.post("/sessions", json={"user_id": "u1", "thread_id": "t-ai"}, headers=headers).json()
        resp = tc.post(
            "/memory/save-turns",
            json={"session_id": sess["session_id"], "turns": 1},
            headers=headers,
        )
        assert resp.status_code == 200
        assert resp.json()["saved_count"] == 1
        assert resp.json()["turns_scanned"] == 1

    app_zero, _ = _make_app(messages=[], llm=None)
    with TestClient(app_zero) as tc:
        sess = tc.post("/sessions", json={"user_id": "u1", "thread_id": "t-0"}, headers=headers).json()

        async def _check_async() -> None:
            transport = httpx.ASGITransport(app=app_zero)
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://testserver",
                headers=headers,
            ) as raw:
                agw = AsyncGatewayClient("http://testserver", token="tok", client=raw)
                res = await agw.save_memory_turns(sess["session_id"], turns=2, user_id="u1")
                assert res["saved_count"] == 0
                assert res["saved_ids"] == []
                assert res["turns_scanned"] == 0

        asyncio.run(_check_async())
