"""Batch 1 tests for GatewayClient / AsyncGatewayClient & non-blocking execution init."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from engram.backend.app.client.gateway_client import (
    AsyncGatewayClient,
    GatewayAuthError,
    GatewayClient,
    GatewayConnectionError,
    GatewayTimeoutError,
)
from engram.backend.app.gateway.main import create_app


def test_exception_hierarchy() -> None:
    assert issubclass(GatewayTimeoutError, GatewayConnectionError)
    assert issubclass(GatewayAuthError, GatewayConnectionError)


def test_connect_timeout_respects_min_5s() -> None:
    with GatewayClient("http://127.0.0.1:8000", timeout=300.0) as gw:
        assert gw._client.timeout.connect == 5.0
        assert gw._client.timeout.read == 300.0

    with GatewayClient("http://127.0.0.1:8000", timeout=2.0) as gw_short:
        assert gw_short._client.timeout.connect == 2.0
        assert gw_short._client.timeout.read == 2.0

    async def _check_async() -> None:
        async with AsyncGatewayClient("http://127.0.0.1:8000", timeout=300.0) as agw:
            assert agw._client.timeout.connect == 5.0
            assert agw._client.timeout.read == 300.0
        async with AsyncGatewayClient("http://127.0.0.1:8000", timeout=1.5) as agw_short:
            assert agw_short._client.timeout.connect == 1.5
            assert agw_short._client.timeout.read == 1.5

    asyncio.run(_check_async())


def test_sync_client_timeout_and_auth_errors_and_capabilities_refresh() -> None:
    seen_queries: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            raise httpx.ReadTimeout("timed out", request=request)
        if request.url.path == "/status":
            return httpx.Response(401, json={"detail": "unauthorized"})
        if request.url.path == "/sessions":
            return httpx.Response(403, json={"detail": "forbidden"})
        if request.url.path == "/capabilities":
            seen_queries.append(request.url.query.decode("utf-8"))
            return httpx.Response(200, json={"capabilities": [], "has_broken": False})
        if request.url.path.endswith("/research"):
            raise httpx.ConnectTimeout("connect timeout", request=request)
        return httpx.Response(404)

    http_client = httpx.Client(base_url="http://testserver", transport=httpx.MockTransport(_handler))
    gw = GatewayClient("http://testserver", client=http_client)

    with pytest.raises(GatewayTimeoutError):
        gw.health()
    with pytest.raises(GatewayConnectionError):
        gw.health()

    with pytest.raises(GatewayAuthError):
        gw.status()
    with pytest.raises(GatewayConnectionError):
        gw.list_sessions()

    with pytest.raises(GatewayTimeoutError):
        gw.run_research("sess-1", question="hi")

    gw.capabilities()
    gw.capabilities(refresh=True)
    assert seen_queries == ["", "refresh=true"]


@pytest.mark.asyncio
async def test_async_client_timeout_and_auth_errors_and_capabilities_refresh() -> None:
    seen_queries: list[str] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            raise httpx.ReadTimeout("timed out", request=request)
        if request.url.path == "/status":
            return httpx.Response(401, json={"detail": "unauthorized"})
        if request.url.path == "/sessions":
            return httpx.Response(403, json={"detail": "forbidden"})
        if request.url.path == "/capabilities":
            seen_queries.append(request.url.query.decode("utf-8"))
            return httpx.Response(200, json={"capabilities": [], "has_broken": False})
        if request.url.path.endswith("/stream") or request.url.path.endswith("/chat"):
            raise httpx.ReadTimeout("stream timed out", request=request)
        return httpx.Response(404)

    async_http = httpx.AsyncClient(
        base_url="http://testserver", transport=httpx.MockTransport(_handler)
    )
    async with AsyncGatewayClient("http://testserver", client=async_http) as gw:
        with pytest.raises(GatewayTimeoutError):
            await gw.health()
        with pytest.raises(GatewayAuthError):
            await gw.status()
        with pytest.raises(GatewayAuthError):
            await gw.list_sessions()

        with pytest.raises(GatewayTimeoutError):
            async for _ in gw.resume_stream("run-1"):
                pass

        with pytest.raises(GatewayTimeoutError):
            async for _ in gw.stream_chat("sess-1", message="hi", auto_resume=False):
                pass

        await gw.capabilities()
        await gw.capabilities(refresh=True)

    assert seen_queries == ["", "refresh=true"]


def test_execution_init_offloads_blocking_calls_to_worker_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ENGRAM_GATEWAY_DB", "memory")
    monkeypatch.setenv("ENGRAM_CHECKPOINT_SQLITE_PATH", ":memory:")
    monkeypatch.delenv("ENGRAM_PG_DSN", raising=False)
    monkeypatch.delenv("ENGRAM_CHECKPOINT_DSN", raising=False)
    monkeypatch.delenv("ENGRAM_RUNS_PG_DSN", raising=False)

    loop_thread_ids: list[int] = []
    init_thread_ids: list[int] = []

    class _RunManager:
        def create_run(self, **kwargs):
            init_thread_ids.append(threading.get_ident())
            return SimpleNamespace(
                run_id="run-nb-1",
                thread_id=kwargs["thread_id"],
                journal=None,
                events_path=tmp_path / "events.jsonl",
                output_dir=tmp_path,
            )

        def mark_running(self, run_id: str) -> None:
            init_thread_ids.append(threading.get_ident())

        def mark_success(self, run_id: str, **kwargs) -> None:
            pass

        def mark_failed(self, run_id: str, error: str) -> None:
            pass

        def mark_cancelled(self, run_id: str, reason: str = "") -> None:
            pass

    class _Graph:
        async def astream(self, *_args, **_kwargs):
            loop_thread_ids.append(threading.get_ident())
            if False:
                yield {}

    runtime = SimpleNamespace(
        run_manager=_RunManager(),
        researcher_model_name="deepseek-chat",
        config=SimpleNamespace(runtime=SimpleNamespace(expert_mode=False, logs_root=str(tmp_path))),
        leader_agent=SimpleNamespace(graph=_Graph()),
        switch_model=lambda p, m: init_thread_ids.append(threading.get_ident()) or runtime,
    )

    app = create_app(runtime_factory=lambda: runtime)
    with TestClient(app) as client:
        sess = client.post("/sessions", json={}).json()
        resp = client.post(
            f"/sessions/{sess['session_id']}/chat",
            json={"message": "hello", "provider": "deepseek"},
        )
    assert resp.status_code == 200
    assert loop_thread_ids
    assert init_thread_ids
    # switch_model / create_run / mark_running 均在工作线程中执行，未阻塞事件循环线程
    assert all(tid != loop_thread_ids[0] for tid in init_thread_ids)
