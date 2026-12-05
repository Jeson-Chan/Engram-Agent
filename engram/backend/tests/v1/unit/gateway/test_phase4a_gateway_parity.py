"""Stage 4A 门禁测试：Steer / Report / 增强 Status / MCP & Skill 受控管理端点与统一客户端 SDK。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from engram.backend.agents.mcp.guards.credential_sanitizer import CredentialSanitizer
from engram.backend.agents.middlewares.steer_queue import get_steer_queues
from engram.backend.app.client.gateway_client import (
    AsyncGatewayClient,
    GatewayClient,
    GatewayConnectionError,
    GatewayRunError,
    SSEFrame,
    sse_frame_to_stream_event,
)
from engram.backend.app.gateway.main import create_app


@dataclass
class _FakeReportResult:
    final_report: str


@dataclass
class _FakeArtifact:
    path: str


class _FakeGraph:
    def __init__(self, states: dict[str, dict[str, Any]] | None = None) -> None:
        self._states = states or {}

    async def aget_state(self, config: dict[str, Any]) -> Any:
        tid = config["configurable"]["thread_id"]
        return SimpleNamespace(values=self._states.get(tid, {}))


class _FakeReporter:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.seen_states: list[dict[str, Any]] = []

    def generate_report(self, state: dict[str, Any], run_context: Any = None) -> _FakeReportResult:
        if self.fail:
            raise RuntimeError("reporter exploded")
        self.seen_states.append(dict(state))
        topic = state.get("research_question") or "default-topic"
        return _FakeReportResult(final_report=f"# Report: {topic}\n\nSummary body.")


class _FakeArtifactStore:
    def __init__(self, base: Path) -> None:
        self.base = base

    def save_artifact(
        self,
        *,
        content: str,
        output_dir: Path,
        title: str,
        filename: str,
        metadata: dict[str, Any],
    ) -> _FakeArtifact:
        out = Path(output_dir) / filename
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(content, encoding="utf-8")
        return _FakeArtifact(path=str(out))


class _FakeMcpLoader:
    def __init__(self) -> None:
        self.sanitizer = CredentialSanitizer()
        self.health: dict[str, dict[str, Any]] = {}

    def get_server_health(self, name: str) -> dict[str, Any] | None:
        return self.health.get(name)


class _FakeMcpManager:
    def __init__(self) -> None:
        self._loader = _FakeMcpLoader()
        self.servers: dict[str, dict[str, Any]] = {
            "docs": {
                "name": "docs",
                "transport": "http",
                "tool_count": 2,
                "health_state": "healthy",
            }
        }
        self.fail_next_error: str | None = None
        self.refresh_calls = 0

    def list_servers(self) -> list[dict[str, Any]]:
        return list(self.servers.values())

    async def add_server(self, cfg: Any) -> bool:
        if self.fail_next_error is not None:
            self._loader.health[cfg.name] = {
                "status": "unhealthy",
                "error": self.fail_next_error,
            }
            self.fail_next_error = None
            return False
        self.servers[cfg.name] = {
            "name": cfg.name,
            "transport": cfg.transport,
            "tool_count": 1,
            "health_state": "healthy",
        }
        return True

    async def remove_server(self, name: str) -> bool:
        return self.servers.pop(name, None) is not None

    async def refresh(self) -> None:
        await asyncio.sleep(0.01)
        self.refresh_calls += 1


class _FakeSkillStore:
    def __init__(self) -> None:
        self._active = [
            SimpleNamespace(skill_id="sk-1", name="deep-research"),
        ]

    def list_active(self) -> list[Any]:
        return list(self._active)

    def get_active(self, name: str) -> Any | None:
        return next((s for s in self._active if s.name == name), None)

    def get_evolution_history(self, name: str, limit: int = 5) -> list[dict[str, Any]]:
        return [
            {
                "gate_decision": "accept",
                "evolution_type": "refine",
                "trigger": "manual",
                "eval_score": 0.91,
                "timestamp": "2026-12-05T10:00:00Z",
            }
        ]

    def get_judgments(self, skill_id: str, limit: int = 5) -> list[Any]:
        return [
            SimpleNamespace(
                skill_applied=True,
                task_id="task-1",
                timestamp="2026-12-05T09:50:00Z",
                deviation_note="",
            )
        ]

    def get_metrics(self, skill_id: str) -> Any | None:
        return None

    def get_usage_stats(self, skill_id: str, window: int = 20) -> list[Any]:
        return []


class _FakeEvolutionManager:
    def __init__(self) -> None:
        self.next_version_id: str | None = "ver-002"
        self.next_decision: str = "accept"

    def run_cycle(self) -> list[Any]:
        return [
            SimpleNamespace(
                skill_name="deep-research",
                evolution_type="refine",
                eval_score=0.88,
                gate_decision=self.next_decision,
                created_version_id=self.next_version_id,
            )
        ]

    def evolve_skill(self, name: str) -> Any:
        if name == "missing":
            raise ValueError(f"Skill not found: {name}")
        return SimpleNamespace(
            skill_name=name,
            evolution_type="refine",
            eval_score=0.92,
            gate_decision=self.next_decision,
            created_version_id=self.next_version_id,
        )

    def capture_skill(self, pattern: str, name: str) -> Any:
        return SimpleNamespace(
            skill_name=name or "captured-skill",
            evolution_type="capture",
            eval_score=0.85,
            gate_decision=self.next_decision,
            created_version_id=self.next_version_id,
        )


class _FakeSkillManager:
    def __init__(self) -> None:
        self.store = _FakeSkillStore()
        self._evo = _FakeEvolutionManager()

    def list_skills(self) -> list[dict[str, Any]]:
        return [
            {"name": "deep-research", "description": "Deep web synthesis skill"},
        ]

    def search_builtin_skills(self, query: str) -> list[dict[str, Any]]:
        return [
            {
                "name": "deep-research",
                "description": "duplicate active",
                "category": "research",
                "is_active": True,
            },
            {
                "name": "research-citation",
                "description": "Citation verification",
                "category": "research",
                "is_active": False,
            },
        ]

    def get_evolution_manager(self) -> _FakeEvolutionManager:
        return self._evo


class _FakeRuntime:
    def __init__(
        self,
        tmp_path: Path,
        *,
        reporter: _FakeReporter | None = None,
        mcp_manager: _FakeMcpManager | None = None,
        skill_manager: _FakeSkillManager | None = None,
    ) -> None:
        self.thread_id = "default-runtime-thread"
        self.thread_dir = tmp_path / "threads" / self.thread_id
        self.researcher_model_name = "deepseek-chat"
        self.startup_warnings = ("Redis unavailable: using in-memory fallback",)
        self.config = SimpleNamespace(
            runtime=SimpleNamespace(
                expert_mode=False,
                logs_root=str(tmp_path / "logs"),
                max_loop_steps=12,
                graph_node_multiplier=4,
                plan_enabled=False,
                timezone="UTC",
            ),
            reporting=SimpleNamespace(save_artifact=True),
            sandbox=SimpleNamespace(use="local", timeout=60),
        )
        self.mcp_manager = mcp_manager or _FakeMcpManager()
        self.skill_manager = skill_manager or _FakeSkillManager()
        self.reporter = reporter or _FakeReporter()
        self.artifact_store = _FakeArtifactStore(tmp_path)
        self.leader_agent = SimpleNamespace(
            graph=_FakeGraph(
                {
                    "session-thread-1": {
                        "research_question": "Gateway migration status",
                        "messages": [],
                    }
                }
            ),
            tools=[
                SimpleNamespace(name="web_search", description="Search the web"),
            ],
        )
        self.capability_registry = SimpleNamespace(
            get_reporter=lambda: self.reporter,
            get_artifact_store=lambda: self.artifact_store,
            get_model=lambda role: SimpleNamespace(model_name="deepseek-chat", max_tokens=64000),
        )
        self.reload_count = 0

    def reload_mcp_tools(self) -> _FakeRuntime:
        self.reload_count += 1
        return self


@pytest.fixture()
def gateway_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ENGRAM_GATEWAY_DB", "memory")
    monkeypatch.delenv("ENGRAM_PG_DSN", raising=False)
    monkeypatch.delenv("ENGRAM_MEMORY_PG_DSN", raising=False)
    monkeypatch.delenv("ENGRAM_RUNS_PG_DSN", raising=False)
    runtime = _FakeRuntime(tmp_path)
    app = create_app(
        runtime_factory=lambda: runtime,
        bind_host="127.0.0.1",
        auth_token="phase4-secret-token",
    )
    return app, runtime


def test_steer_and_report_endpoints_and_auth(gateway_fixture) -> None:
    app, runtime = gateway_fixture
    headers = {"Authorization": "Bearer phase4-secret-token"}

    with TestClient(app) as client:
        # Unauthenticated rejected with 401
        r_unauth = client.post("/sessions/any/steer", json={"message": "focus"})
        assert r_unauth.status_code == 401
        assert r_unauth.json()["code"] == "unauthorized"

        # Create session with explicit thread_id
        s_resp = client.post(
            "/sessions",
            json={"user_id": "u1", "thread_id": "session-thread-1", "metadata": {"title": "T1"}},
            headers=headers,
        )
        assert s_resp.status_code == 201
        sid = s_resp.json()["session_id"]

        # Blank steer message -> 422
        r_blank = client.post(
            f"/sessions/{sid}/steer", json={"message": "   "}, headers=headers
        )
        assert r_blank.status_code == 422
        assert r_blank.json()["code"] == "invalid_request"

        # Missing session -> 404
        r_404 = client.post(
            "/sessions/no-such-session/steer", json={"message": "hi"}, headers=headers
        )
        assert r_404.status_code == 404

        # Valid steer enqueues onto session.thread_id (NOT runtime.thread_id)
        get_steer_queues().drain("session-thread-1")
        r_ok = client.post(
            f"/sessions/{sid}/steer", json={"message": "Focus on 2026 benchmarks"}, headers=headers
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["queued"] is True
        assert body["thread_id"] == "session-thread-1"
        assert get_steer_queues().drain("session-thread-1") == ["Focus on 2026 benchmarks"]
        assert get_steer_queues().drain(runtime.thread_id) == []

        # Report generation binds session.thread_id & saves artifact
        r_rep = client.post(
            f"/sessions/{sid}/report", json={"topic": "Phase 4 Summary"}, headers=headers
        )
        assert r_rep.status_code == 200
        rep_body = r_rep.json()
        assert rep_body["thread_id"] == "session-thread-1"
        assert "Phase 4 Summary" in rep_body["final_report"]
        assert rep_body["artifact_path"]
        assert Path(rep_body["artifact_path"]).is_file()

        # Report failure returns structured 503
        runtime.reporter.fail = True
        r_fail = client.post(f"/sessions/{sid}/report", json={}, headers=headers)
        assert r_fail.status_code == 503
        assert r_fail.json()["code"] == "service_unavailable"


def test_enriched_status_fields(gateway_fixture) -> None:
    app, _runtime = gateway_fixture
    headers = {"Authorization": "Bearer phase4-secret-token"}

    with TestClient(app) as client:
        resp = client.get("/status", headers=headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["model"] == "deepseek-chat"
        assert data["context_window"] > 0
        assert data["default_max_loop_steps"] == 12
        assert data["startup_warnings"] == ["Redis unavailable: using in-memory fallback"]
        assert isinstance(data["tools"], list)
        assert isinstance(data["mcp_tool_count"], int)
        assert "phase4-secret-token" not in resp.text


def test_mcp_endpoints_auth_sanitization_and_concurrency(gateway_fixture) -> None:
    app, runtime = gateway_fixture
    headers = {"Authorization": "Bearer phase4-secret-token"}

    with TestClient(app) as client:
        assert client.get("/mcp/servers").status_code == 401
        assert client.post("/mcp/reload").status_code == 401

        r_list = client.get("/mcp/servers", headers=headers)
        assert r_list.status_code == 200
        assert r_list.json()["enabled"] is True
        assert r_list.json()["servers"][0]["name"] == "docs"

        # Secret sanitization gate: failing add_server MUST NOT echo X-API-Key or --password
        secret_key = "LiveApiSecret987654"
        secret_pwd = "SuperSecretPwd99"
        runtime.mcp_manager.fail_next_error = (
            f"Upstream rejected X-API-Key={secret_key} with arg {secret_pwd}"
        )
        r_bad = client.post(
            "/mcp/servers",
            json={
                "name": "bad-srv",
                "transport": "http",
                "url": "https://example.invalid/mcp",
                "headers": {"X-API-Key": secret_key},
                "args": ["--password", secret_pwd],
            },
            headers=headers,
        )
        assert r_bad.status_code == 502
        assert secret_key not in r_bad.text
        assert secret_pwd not in r_bad.text

        # Successful add + reload + delete
        r_add = client.post(
            "/mcp/servers",
            json={
                "name": "calc",
                "transport": "stdio",
                "command": "python",
                "args": ["-m", "calc"],
            },
            headers=headers,
        )
        assert r_add.status_code == 200
        assert r_add.json()["added"] is True
        assert any(s["name"] == "calc" for s in r_add.json()["servers"])
        assert runtime.reload_count == 1

        r_rel = client.post("/mcp/reload", headers=headers)
        assert r_rel.status_code == 200
        assert r_rel.json()["reloaded"] is True
        assert runtime.mcp_manager.refresh_calls == 1
        assert runtime.reload_count == 2

        r_del = client.delete("/mcp/servers/calc", headers=headers)
        assert r_del.status_code == 200
        assert r_del.json()["removed"] is True
        assert all(s["name"] != "calc" for s in r_del.json()["servers"])

        r_del_missing = client.delete("/mcp/servers/nonexistent", headers=headers)
        assert r_del_missing.status_code == 404


def test_skill_endpoints_and_persistence_failure_gate(gateway_fixture) -> None:
    app, runtime = gateway_fixture
    headers = {"Authorization": "Bearer phase4-secret-token"}

    with TestClient(app) as client:
        assert client.get("/skills").status_code == 401
        assert client.post("/skills/evolve", json={"mode": "cycle"}).status_code == 401

        r_list = client.get("/skills", headers=headers)
        assert r_list.status_code == 200
        assert r_list.json()["skills"][0]["name"] == "deep-research"

        # Query merges active + builtin without duplicate names
        r_search = client.get("/skills", params={"q": "research"}, headers=headers)
        assert r_search.status_code == 200
        names = [s["name"] for s in r_search.json()["skills"]]
        assert names == ["deep-research", "research-citation"]

        r_info_all = client.get("/skills/info", headers=headers)
        assert r_info_all.status_code == 200
        assert r_info_all.json()["items"][0]["skill_name"] == "deep-research"

        r_info_one = client.get("/skills/deep-research/info", headers=headers)
        assert r_info_one.status_code == 200
        assert r_info_one.json()["skill_name"] == "deep-research"
        assert len(r_info_one.json()["recent_evolutions"]) == 1

        assert client.get("/skills/unknown/info", headers=headers).status_code == 404

        # Evolution accepted when created_version_id is present
        r_evo = client.post(
            "/skills/evolve",
            json={"mode": "skill", "skill_name": "deep-research"},
            headers=headers,
        )
        assert r_evo.status_code == 200
        assert r_evo.json()["accepted"] is True

        # Phase 3B invariant: if version persistence failed (created_version_id=None), MUST NOT report accepted=True
        runtime.skill_manager._evo.next_version_id = None
        r_evo_fail = client.post(
            "/skills/evolve",
            json={"mode": "capture", "skill_name": "new-cap", "pattern": "always verify"},
            headers=headers,
        )
        assert r_evo_fail.status_code == 200
        assert r_evo_fail.json()["accepted"] is False


@pytest.mark.asyncio
async def test_async_and_sync_gateway_clients_and_sse_normalization(gateway_fixture) -> None:
    app, _runtime = gateway_fixture

    # Ensure lifespan runs so app.state.runtime is populated
    with TestClient(app) as sync_tc:
        sync_client = GatewayClient(
            "http://testserver",
            token="phase4-secret-token",
            client=sync_tc,
        )
        st = sync_client.status()
        assert st["model"] == "deepseek-chat"
        sess = sync_client.create_session(thread_id="session-thread-1", metadata={"title": "Sync"})
        sid = sess["session_id"]
        patched = sync_client.patch_session(sid, title="Renamed")
        assert patched["metadata"]["title"] == "Renamed"
        assert sync_client.steer(sid, message="Check citations")["queued"] is True
        rep = sync_client.generate_report(sid, topic="Sync Topic")
        assert "Sync Topic" in rep["final_report"]
        assert sync_client.list_mcp_servers()["enabled"] is True
        assert sync_client.list_skills(q="research")["enabled"] is True
        assert sync_client.delete_session(sid) is True

        # AsyncGatewayClient over ASGI transport
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"Authorization": "Bearer phase4-secret-token"},
        ) as raw_async:
            async_client = AsyncGatewayClient(
                "http://testserver",
                token="phase4-secret-token",
                client=raw_async,
            )
            a_status = await async_client.status()
            assert a_status["default_max_loop_steps"] == 12
            a_sess = await async_client.create_session(thread_id="session-thread-1")
            a_sid = a_sess["session_id"]
            assert (await async_client.steer(a_sid, message="Async steer"))["queued"] is True
            assert (await async_client.reload_mcp())["reloaded"] is True
            assert (await async_client.list_skills_info())["enabled"] is True
            assert (await async_client.get_skill_info("deep-research"))["skill_name"] == "deep-research"
            evo_res = await async_client.evolve_skills(mode="cycle")
            assert evo_res["processed"] == 1

            # Unauthorized check raises GatewayConnectionError
            bad_client = AsyncGatewayClient(
                "http://testserver",
                token="wrong-token",
                client=httpx.AsyncClient(transport=transport, base_url="http://testserver"),
            )
            try:
                with pytest.raises(GatewayConnectionError):
                    await bad_client.status()
            finally:
                await bad_client._client.aclose()

            # 404 raises GatewayRunError
            with pytest.raises(GatewayRunError):
                await async_client.get_skill_info("does-not-exist")

    # SSE frame normalization
    err_ev = sse_frame_to_stream_event(
        SSEFrame(event="error", data={"error": "boom"}, event_id="run1:9")
    )
    assert err_ev["type"] == "error"
    assert err_ev["content"] == "boom"
    assert err_ev["event_id"] == "run1:9"

    tool_ev = sse_frame_to_stream_event(
        SSEFrame(
            event="tool_start",
            data={"type": "tool_start", "tool_name": "web_search", "tool_args": {"q": "engram"}},
            event_id="run1:2",
        )
    )
    assert tool_ev["type"] == "tool_start"
    assert tool_ev["tool_name"] == "web_search"
    assert tool_ev["tool_args"] == {"q": "engram"}
