"""最小 GatewayClient 与 `engram run` 产物本地落盘（Phase 1）。

支持：
- Bearer Token 鉴权（不泄漏 Token 到异常或日志）
- 会话创建/列表、消息/Run 查询、取消、SSE 执行流消费（chat / research）
- 原始 `events.jsonl` 与最终报告 `final_report.md` 拉取
- 本地/远程模式自动判别：服务端路径本机不可见时自动下载落盘到本机目录
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

_VALID_TERMINAL_SSE_EVENTS = frozenset({"done", "error", "cancelled"})
_SNAPSHOT_REQUIRED_SSE_EVENT = "buffer_truncated"

_PROJECT_ROOT = Path(__file__).resolve().parents[4]


def _seg(value: str) -> str:
    """Percent-encode a single URL path segment so `../` cannot traverse routes."""
    return quote(str(value), safe="")


class GatewayClientError(RuntimeError):
    """Gateway 客户端基类错误。"""


class GatewayConnectionError(GatewayClientError):
    """网关连接、超时或鉴权失败（CLI 退出码 2）。"""


class GatewayTimeoutError(GatewayConnectionError):
    """网关请求超时。"""


class GatewayAuthError(GatewayConnectionError):
    """网关鉴权失败（HTTP 401/403）。"""


class GatewayStreamIncompleteError(GatewayConnectionError):
    """SSE 流在收到有效终态前提前结束或续传次数耗尽。"""

    def __init__(
        self,
        message: str,
        *,
        run_id: str | None = None,
        last_event_id: str | None = None,
        attempts: int = 0,
    ) -> None:
        super().__init__(message)
        self.run_id = run_id
        self.last_event_id = last_event_id
        self.attempts = attempts


class GatewayRunError(GatewayClientError):
    """网关执行失败或业务参数错误（CLI 退出码 1）。"""


@dataclass(frozen=True)
class SSEFrame:
    event: str
    data: dict[str, Any]
    event_id: str | None = None


def sse_frame_to_stream_event(frame: SSEFrame) -> dict[str, Any]:
    """将 Gateway SSEFrame 无损归一化为 TUI/CLI 渲染层消费的 StreamEvent 字典。"""
    data = dict(frame.data) if isinstance(frame.data, dict) else {}
    ev_type = str(frame.event or data.get("type") or "message")
    event: dict[str, Any] = dict(data)
    event["type"] = ev_type
    if ev_type in ("subagent_start", "subagent_progress", "subagent_end"):
        event["content"] = str(data.get("content") or data.get("summary_preview") or "")
        event["tool_name"] = data.get("tool_name")
        event["tool_args"] = data.get("tool_args")
        event["tool_result"] = (
            data.get("content") if ev_type == "subagent_end" else data.get("tool_result")
        )
        event["msg_id"] = data.get("msg_id")
        event["subagent_id"] = data.get("subagent_id")
        event["goal"] = data.get("goal")
        event["status"] = data.get("status")
        event["step"] = data.get("step")
        event["duration_seconds"] = data.get("duration_seconds")
    elif ev_type == "error":
        event["content"] = str(
            data.get("content")
            or data.get("error")
            or data.get("detail")
            or "unknown gateway error"
        )
    else:
        event.setdefault("content", "")
    event.setdefault("tool_name", None)
    event.setdefault("tool_args", None)
    event.setdefault("tool_result", None)
    if "round" in data:
        event["round"] = data["round"]
    if "max_rounds" in data:
        event["max_rounds"] = data["max_rounds"]
    if frame.event_id is not None:
        event.setdefault("event_id", frame.event_id)
    return event


@dataclass(frozen=True)
class GatewayRunResult:
    run_id: str
    session_id: str
    final_report: str
    events_path: str | None = None
    report_path: str | None = None
    status: str = "success"


def _iter_sse_frames(lines: Iterator[str]) -> Iterator[SSEFrame]:
    """解析标准 SSE 文本行流为 SSEFrame。"""
    event_type = "message"
    event_id: str | None = None
    data_lines: list[str] = []

    for raw_line in lines:
        line = raw_line.rstrip("\r\n")
        if not line:
            if data_lines:
                raw_data = "\n".join(data_lines)
                try:
                    parsed = json.loads(raw_data)
                    if not isinstance(parsed, dict):
                        parsed = {"data": parsed}
                except ValueError:
                    parsed = {"raw": raw_data}
                yield SSEFrame(event=event_type, data=parsed, event_id=event_id)
            event_type = "message"
            event_id = None
            data_lines = []
            continue
        if line.startswith(":"):
            continue
        field_name, sep, value = line.partition(":")
        if not sep:
            continue
        if value.startswith(" "):
            value = value[1:]
        if field_name == "event":
            event_type = value
        elif field_name == "id":
            event_id = value
        elif field_name == "data":
            data_lines.append(value)

    if data_lines:
        raw_data = "\n".join(data_lines)
        try:
            parsed = json.loads(raw_data)
            if not isinstance(parsed, dict):
                parsed = {"data": parsed}
        except ValueError:
            parsed = {"raw": raw_data}
        yield SSEFrame(event=event_type, data=parsed, event_id=event_id)


def _check_response_status(resp: httpx.Response, *, context: str) -> None:
    if resp.status_code in (401, 403):
        raise GatewayAuthError(
            f"{context}: authentication failed (HTTP {resp.status_code})"
        )
    if resp.status_code >= 500:
        detail = _extract_error_detail(resp)
        raise GatewayRunError(f"{context}: gateway error (HTTP {resp.status_code}): {detail}")
    if resp.status_code >= 400:
        detail = _extract_error_detail(resp)
        raise GatewayRunError(f"{context}: request failed (HTTP {resp.status_code}): {detail}")


class GatewayClient:
    """同步 HTTP + SSE Gateway 客户端（供 `engram run` 与脚本使用）。"""

    def __init__(
        self,
        base_url: str,
        *,
        token: str | None = None,
        timeout: float = 300.0,
        client: httpx.Client | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._token = token
        self._timeout = timeout
        self._owns_client = client is None
        headers: dict[str, str] = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._client = client or httpx.Client(
            base_url=self.base_url,
            headers=headers,
            timeout=httpx.Timeout(timeout, connect=min(float(timeout), 5.0)),
            trust_env=False,
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> GatewayClient:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        out: dict[str, str] = {}
        if self._token:
            out["Authorization"] = f"Bearer {self._token}"
        if extra:
            out.update(extra)
        return out

    def _check_status(self, resp: httpx.Response, *, context: str) -> None:
        _check_response_status(resp, context=context)

    def _send(self, fn: Callable[[], httpx.Response], *, context: str) -> httpx.Response:
        try:
            return fn()
        except httpx.TimeoutException as exc:
            raise GatewayTimeoutError(f"{context} timed out: {exc}") from exc
        except httpx.HTTPError as exc:
            raise GatewayConnectionError(f"{context} failed: {exc}") from exc

    def health(self) -> dict[str, Any]:
        resp = self._send(
            lambda: self._client.get("/health", headers=self._headers()),
            context="gateway health check",
        )
        self._check_status(resp, context="health")
        return resp.json()

    def create_session(
        self,
        *,
        user_id: str = "default-user",
        thread_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"user_id": user_id, "metadata": metadata or {}}
        if thread_id:
            body["thread_id"] = thread_id
        resp = self._send(
            lambda: self._client.post("/sessions", json=body, headers=self._headers()),
            context="create_session",
        )
        self._check_status(resp, context="create_session")
        return resp.json()

    def list_sessions(self, *, user_id: str | None = None) -> list[dict[str, Any]]:
        params = {"user_id": user_id} if user_id else None
        resp = self._send(
            lambda: self._client.get("/sessions", params=params, headers=self._headers()),
            context="list_sessions",
        )
        self._check_status(resp, context="list_sessions")
        return resp.json()

    def get_messages(self, session_id: str) -> list[dict[str, Any]]:
        resp = self._send(
            lambda: self._client.get(
                f"/sessions/{_seg(session_id)}/messages", headers=self._headers()
            ),
            context="get_messages",
        )
        self._check_status(resp, context="get_messages")
        return resp.json()

    def get_runs(self, session_id: str) -> list[dict[str, Any]]:
        resp = self._send(
            lambda: self._client.get(
                f"/sessions/{_seg(session_id)}/runs", headers=self._headers()
            ),
            context="get_runs",
        )
        self._check_status(resp, context="get_runs")
        return resp.json()

    def cancel(self, session_id: str) -> dict[str, Any]:
        resp = self._send(
            lambda: self._client.post(
                f"/sessions/{_seg(session_id)}/cancel", headers=self._headers()
            ),
            context="cancel",
        )
        self._check_status(resp, context="cancel")
        return resp.json()

    def patch_session(self, session_id: str, *, title: str) -> dict[str, Any]:
        resp = self._send(
            lambda: self._client.patch(
                f"/sessions/{_seg(session_id)}",
                json={"title": title},
                headers=self._headers(),
            ),
            context="patch_session",
        )
        self._check_status(resp, context="patch_session")
        return resp.json()

    def delete_session(self, session_id: str) -> bool:
        resp = self._send(
            lambda: self._client.delete(
                f"/sessions/{_seg(session_id)}", headers=self._headers()
            ),
            context="delete_session",
        )
        if resp.status_code == 404:
            return False
        self._check_status(resp, context="delete_session")
        return resp.status_code == 204

    def status(self) -> dict[str, Any]:
        resp = self._send(
            lambda: self._client.get("/status", headers=self._headers()),
            context="status",
        )
        self._check_status(resp, context="status")
        return resp.json()

    def install_pi_cli(self) -> dict[str, Any]:
        resp = self._send(
            lambda: self._client.post(
                "/multiagent/pi/install", headers=self._headers(), timeout=310.0
            ),
            context="install_pi_cli",
        )
        self._check_status(resp, context="install_pi_cli")
        return resp.json()

    def get_config(self) -> dict[str, Any]:
        resp = self._send(
            lambda: self._client.get("/config", headers=self._headers()),
            context="get_config",
        )
        self._check_status(resp, context="get_config")
        return resp.json()

    def update_config(self, updates: dict[str, str]) -> dict[str, Any]:
        resp = self._send(
            lambda: self._client.put(
                "/config", json={"updates": updates}, headers=self._headers()
            ),
            context="update_config",
        )
        self._check_status(resp, context="update_config")
        return resp.json()

    def capabilities(self, refresh: bool = False) -> dict[str, Any]:
        params = {"refresh": "true"} if refresh else None
        resp = self._send(
            lambda: self._client.get("/capabilities", params=params, headers=self._headers()),
            context="capabilities",
        )
        self._check_status(resp, context="capabilities")
        return resp.json()

    def run_events(self, run_id: str, *, limit: int = 300) -> dict[str, Any]:
        resp = self._send(
            lambda: self._client.get(
                f"/runs/{_seg(run_id)}/events",
                params={"limit": limit},
                headers=self._headers(),
            ),
            context="run_events",
        )
        self._check_status(resp, context="run_events")
        return resp.json()

    def memory_stats(self, *, user_id: str | None = None) -> dict[str, Any]:
        params = {"user_id": user_id} if user_id else None
        resp = self._send(
            lambda: self._client.get(
                "/memory/stats", params=params, headers=self._headers()
            ),
            context="memory_stats",
        )
        self._check_status(resp, context="memory_stats")
        return resp.json()

    def memory_traces(
        self,
        *,
        user_id: str | None = None,
        q: str | None = None,
        type: str | None = None,
        status: str | None = None,
        layer: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"limit": limit}
        if user_id:
            params["user_id"] = user_id
        if q:
            params["q"] = q
        if type:
            params["type"] = type
        if status:
            params["status"] = status
        if layer:
            params["layer"] = layer
        resp = self._send(
            lambda: self._client.get(
                "/memory/traces", params=params, headers=self._headers()
            ),
            context="memory_traces",
        )
        self._check_status(resp, context="memory_traces")
        return resp.json()

    def recall_memory(
        self,
        *,
        q: str,
        user_id: str | None = None,
        top_k: int = 5,
        type: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"q": q, "top_k": top_k}
        if user_id:
            params["user_id"] = user_id
        if type:
            params["type"] = type
        resp = self._send(
            lambda: self._client.get(
                "/memory/recall", params=params, headers=self._headers()
            ),
            context="recall_memory",
        )
        self._check_status(resp, context="recall_memory")
        return resp.json()

    def memory_delete(
        self,
        *,
        trace_id: str | None = None,
        user_id: str | None = None,
        preview: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if trace_id is not None:
            params["trace_id"] = trace_id
        if user_id is not None:
            params["user_id"] = user_id
        if preview:
            params["preview"] = "true"
        resp = self._send(
            lambda: self._client.delete(
                "/memory/traces", params=params, headers=self._headers()
            ),
            context="memory_delete",
        )
        self._check_status(resp, context="memory_delete")
        return resp.json()

    def create_memory_trace(
        self,
        *,
        content: str,
        type: str = "episodic",
        importance: float = 0.7,
        user_id: str = "default-user",
        thread_id: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "content": content,
            "type": type,
            "importance": importance,
            "user_id": user_id,
        }
        if thread_id is not None:
            body["thread_id"] = thread_id
        resp = self._send(
            lambda: self._client.post(
                "/memory/traces", json=body, headers=self._headers()
            ),
            context="create_memory_trace",
        )
        self._check_status(resp, context="create_memory_trace")
        return resp.json()

    def consolidate_memory(
        self,
        *,
        session_id: str | None = None,
        user_id: str | None = None,
        force: bool = True,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"force": force}
        if session_id is not None:
            body["session_id"] = session_id
        if user_id is not None:
            body["user_id"] = user_id
        resp = self._send(
            lambda: self._client.post(
                "/memory/consolidate", json=body, headers=self._headers()
            ),
            context="consolidate_memory",
        )
        self._check_status(resp, context="consolidate_memory")
        return resp.json()

    def save_memory_turns(
        self,
        session_id: str,
        *,
        turns: int = 1,
        user_id: str = "default-user",
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "session_id": session_id,
            "turns": turns,
            "user_id": user_id,
        }
        resp = self._send(
            lambda: self._client.post(
                "/memory/save-turns", json=body, headers=self._headers()
            ),
            context="save_memory_turns",
        )
        self._check_status(resp, context="save_memory_turns")
        return resp.json()

    def steer(self, session_id: str, *, message: str) -> dict[str, Any]:
        resp = self._send(
            lambda: self._client.post(
                f"/sessions/{_seg(session_id)}/steer",
                json={"message": message},
                headers=self._headers(),
            ),
            context="steer",
        )
        self._check_status(resp, context="steer")
        return resp.json()

    def generate_report(
        self, session_id: str, *, topic: str | None = None
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if topic is not None:
            body["topic"] = topic
        resp = self._send(
            lambda: self._client.post(
                f"/sessions/{_seg(session_id)}/report",
                json=body,
                headers=self._headers(),
            ),
            context="generate_report",
        )
        self._check_status(resp, context="generate_report")
        return resp.json()

    def list_mcp_servers(self) -> dict[str, Any]:
        resp = self._send(
            lambda: self._client.get("/mcp/servers", headers=self._headers()),
            context="list_mcp_servers",
        )
        self._check_status(resp, context="list_mcp_servers")
        return resp.json()

    def add_mcp_server(self, payload: dict[str, Any]) -> dict[str, Any]:
        resp = self._send(
            lambda: self._client.post(
                "/mcp/servers", json=payload, headers=self._headers()
            ),
            context="add_mcp_server",
        )
        self._check_status(resp, context="add_mcp_server")
        return resp.json()

    def remove_mcp_server(self, name: str) -> dict[str, Any]:
        resp = self._send(
            lambda: self._client.delete(
                f"/mcp/servers/{_seg(name)}", headers=self._headers()
            ),
            context="remove_mcp_server",
        )
        self._check_status(resp, context="remove_mcp_server")
        return resp.json()

    def reload_mcp(self) -> dict[str, Any]:
        resp = self._send(
            lambda: self._client.post("/mcp/reload", headers=self._headers()),
            context="reload_mcp",
        )
        self._check_status(resp, context="reload_mcp")
        return resp.json()

    def list_skills(self, *, q: str | None = None) -> dict[str, Any]:
        params = {"q": q} if q else None
        resp = self._send(
            lambda: self._client.get("/skills", params=params, headers=self._headers()),
            context="list_skills",
        )
        self._check_status(resp, context="list_skills")
        return resp.json()

    def list_skills_info(self) -> dict[str, Any]:
        resp = self._send(
            lambda: self._client.get("/skills/info", headers=self._headers()),
            context="list_skills_info",
        )
        self._check_status(resp, context="list_skills_info")
        return resp.json()

    def get_skill_info(self, name: str) -> dict[str, Any]:
        resp = self._send(
            lambda: self._client.get(
                f"/skills/{_seg(name)}/info", headers=self._headers()
            ),
            context="get_skill_info",
        )
        self._check_status(resp, context="get_skill_info")
        return resp.json()

    def evolve_skills(
        self,
        *,
        mode: str = "cycle",
        skill_name: str | None = None,
        pattern: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"mode": mode}
        if skill_name is not None:
            body["skill_name"] = skill_name
        if pattern is not None:
            body["pattern"] = pattern
        resp = self._send(
            lambda: self._client.post(
                "/skills/evolve", json=body, headers=self._headers()
            ),
            context="evolve_skills",
        )
        self._check_status(resp, context="evolve_skills")
        return resp.json()

    def download_events_raw(self, run_id: str) -> str:
        resp = self._send(
            lambda: self._client.get(
                f"/runs/{_seg(run_id)}/events/raw", headers=self._headers()
            ),
            context="download_events_raw",
        )
        self._check_status(resp, context="download_events_raw")
        return resp.text

    def download_report(self, run_id: str) -> str | None:
        resp = self._send(
            lambda: self._client.get(
                f"/runs/{_seg(run_id)}/report", headers=self._headers()
            ),
            context="download_report",
        )
        if resp.status_code == 404:
            return None
        self._check_status(resp, context="download_report")
        return resp.text

    def run_research(
        self,
        session_id: str,
        *,
        question: str,
        expert_mode: bool = True,
        provider: str | None = None,
        model: str | None = None,
        save_artifact: bool = True,
        run_id: str | None = None,
        idempotency_key: str | None = None,
        subagent_dispatch: dict[str, Any] | None = None,
        specialist_override: str | None = None,
        endpoint: str = "research",
    ) -> GatewayRunResult:
        """执行一次 chat/research SSE 流直到终态，返回结构化结果。"""
        payload: dict[str, Any] = {
            "message": question,
            "expert_mode": expert_mode,
            "save_artifact": save_artifact,
        }
        if provider is not None:
            payload["provider"] = provider
        if model is not None:
            payload["model"] = model
        if run_id is not None:
            payload["run_id"] = run_id
        if idempotency_key is not None:
            payload["idempotency_key"] = idempotency_key
        if subagent_dispatch is not None:
            payload["subagent_dispatch"] = subagent_dispatch
        if specialist_override is not None:
            payload["specialist_override"] = specialist_override

        resolved_run_id = run_id or ""
        answer_chunks: list[str] = []
        final_report: str | None = None
        events_path: str | None = None
        report_path: str | None = None
        final_status = "success"

        try:
            with self._client.stream(
                "POST",
                f"/sessions/{_seg(session_id)}/{_seg(endpoint)}",
                json=payload,
                headers=self._headers({"Accept": "text/event-stream"}),
            ) as resp:
                if resp.status_code != 200:
                    resp.read()
                    self._check_status(resp, context=f"session_{endpoint}")
                header_run_id = resp.headers.get("X-Run-Id")
                if header_run_id:
                    resolved_run_id = header_run_id

                for frame in _iter_sse_frames(resp.iter_lines()):
                    data = frame.data
                    if not resolved_run_id and data.get("run_id"):
                        resolved_run_id = str(data["run_id"])
                    if frame.event == "run_started":
                        if data.get("events_path"):
                            events_path = str(data["events_path"])
                    elif frame.event == "answer":
                        content = data.get("content")
                        if content:
                            answer_chunks.append(str(content))
                    elif frame.event == "done":
                        if data.get("final_report") is not None:
                            final_report = str(data["final_report"])
                        if data.get("events_path"):
                            events_path = str(data["events_path"])
                        if data.get("report_path"):
                            report_path = str(data["report_path"])
                        final_status = "success"
                    elif frame.event == "cancelled":
                        final_status = "cancelled"
                    elif frame.event == "error":
                        err = data.get("error") or data.get("detail") or "unknown gateway error"
                        raise GatewayRunError(str(err))
        except httpx.TimeoutException as exc:
            raise GatewayTimeoutError(f"SSE stream timed out: {exc}") from exc
        except httpx.HTTPError as exc:
            raise GatewayConnectionError(f"SSE stream failed: {exc}") from exc

        report_text = final_report if final_report is not None else "".join(answer_chunks)
        return GatewayRunResult(
            run_id=resolved_run_id,
            session_id=session_id,
            final_report=report_text,
            events_path=events_path,
            report_path=report_path,
            status=final_status,
        )


def _extract_error_detail(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        if isinstance(body, dict) and "detail" in body:
            return str(body["detail"])
    except ValueError:
        pass
    return resp.text.strip()[:300] or f"HTTP {resp.status_code}"


def materialize_run_artifacts(
    client: GatewayClient,
    result: GatewayRunResult,
    *,
    logs_root: Path | None = None,
    save_artifact: bool = True,
) -> tuple[str, str | None]:
    """确保 `events.jsonl` 与（可选）`final_report.md` 在本机真实可读。

    - 若服务端返回的路径本机存在可读且未指定自定义 `logs_root`，直接复用原路径；
    - 否则（远程/容器路径本机不可见，或显式指定了 `--logs-root`）自动从网关下载落盘到本机。
    """
    base_dir = Path(logs_root) if logs_root is not None else (_PROJECT_ROOT / ".engram" / "runs")
    target_dir = base_dir / (result.run_id or "unknown-run")

    # 1. events.jsonl
    local_events: str | None = None
    if logs_root is None and result.events_path:
        candidate = Path(result.events_path)
        if candidate.is_file():
            local_events = str(candidate)
    if local_events is None:
        raw_events = client.download_events_raw(result.run_id)
        target_dir.mkdir(parents=True, exist_ok=True)
        events_file = target_dir / "events.jsonl"
        events_file.write_text(raw_events, encoding="utf-8")
        local_events = str(events_file)

    # 2. final_report.md（仅在 save_artifact=True 时）
    local_report: str | None = None
    if save_artifact:
        if logs_root is None and result.report_path:
            candidate = Path(result.report_path)
            if candidate.is_file():
                local_report = str(candidate)
        if local_report is None:
            downloaded = client.download_report(result.run_id)
            report_text = downloaded if downloaded is not None else result.final_report
            target_dir.mkdir(parents=True, exist_ok=True)
            report_file = target_dir / "final_report.md"
            report_file.write_text(report_text, encoding="utf-8")
            local_report = str(report_file)

    return local_events, local_report


async def _aiter_sse_frames(lines: AsyncIterator[str]) -> AsyncIterator[SSEFrame]:
    """异步解析标准 SSE 文本行流为 SSEFrame。"""
    event_type = "message"
    event_id: str | None = None
    data_lines: list[str] = []

    async for raw_line in lines:
        line = raw_line.rstrip("\r\n")
        if not line:
            if data_lines:
                raw_data = "\n".join(data_lines)
                try:
                    parsed = json.loads(raw_data)
                    if not isinstance(parsed, dict):
                        parsed = {"data": parsed}
                except ValueError:
                    parsed = {"raw": raw_data}
                yield SSEFrame(event=event_type, data=parsed, event_id=event_id)
            event_type = "message"
            event_id = None
            data_lines = []
            continue
        if line.startswith(":"):
            continue
        field_name, sep, value = line.partition(":")
        if not sep:
            continue
        if value.startswith(" "):
            value = value[1:]
        if field_name == "event":
            event_type = value
        elif field_name == "id":
            event_id = value
        elif field_name == "data":
            data_lines.append(value)

    if data_lines:
        raw_data = "\n".join(data_lines)
        try:
            parsed = json.loads(raw_data)
            if not isinstance(parsed, dict):
                parsed = {"data": parsed}
        except ValueError:
            parsed = {"raw": raw_data}
        yield SSEFrame(event=event_type, data=parsed, event_id=event_id)


class AsyncGatewayClient:
    """异步 HTTP + SSE Gateway 客户端（Phase 2 统一底座，供 TUI 与异步消费者使用）。

    支持：
    - Bearer Token 鉴权（trust_env=False 防止回环代理劫持）
    - 会话 CRUD、历史消息、Run 记录、取消、原始事件与报告下载
    - `stream_chat` / `stream_research` / `resume_stream`（基于 `Last-Event-ID` 断线续传与 `buffer_truncated` 透出）
    """

    def __init__(
        self,
        base_url: str,
        *,
        token: str | None = None,
        timeout: float = 300.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._token = token
        self._timeout = timeout
        self._owns_client = client is None
        headers: dict[str, str] = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._client = client or httpx.AsyncClient(
            base_url=self.base_url,
            headers=headers,
            timeout=httpx.Timeout(timeout, connect=min(float(timeout), 5.0)),
            trust_env=False,
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> AsyncGatewayClient:
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        await self.aclose()

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        out: dict[str, str] = {}
        if self._token:
            out["Authorization"] = f"Bearer {self._token}"
        if extra:
            out.update(extra)
        return out

    def _check_status(self, resp: httpx.Response, *, context: str) -> None:
        _check_response_status(resp, context=context)

    async def _send(
        self, coro_fn: Callable[[], Awaitable[httpx.Response]], *, context: str
    ) -> httpx.Response:
        try:
            return await coro_fn()
        except httpx.TimeoutException as exc:
            raise GatewayTimeoutError(f"{context} timed out: {exc}") from exc
        except httpx.HTTPError as exc:
            raise GatewayConnectionError(f"{context} failed: {exc}") from exc

    async def health(self) -> dict[str, Any]:
        resp = await self._send(
            lambda: self._client.get("/health", headers=self._headers()),
            context="gateway health check",
        )
        self._check_status(resp, context="health")
        return resp.json()

    async def create_session(
        self,
        *,
        user_id: str = "default-user",
        thread_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"user_id": user_id, "metadata": metadata or {}}
        if thread_id:
            body["thread_id"] = thread_id
        resp = await self._send(
            lambda: self._client.post("/sessions", json=body, headers=self._headers()),
            context="create_session",
        )
        self._check_status(resp, context="create_session")
        return resp.json()

    async def list_sessions(self, *, user_id: str | None = None) -> list[dict[str, Any]]:
        params = {"user_id": user_id} if user_id else None
        resp = await self._send(
            lambda: self._client.get("/sessions", params=params, headers=self._headers()),
            context="list_sessions",
        )
        self._check_status(resp, context="list_sessions")
        return resp.json()

    async def get_messages(self, session_id: str) -> list[dict[str, Any]]:
        resp = await self._send(
            lambda: self._client.get(
                f"/sessions/{_seg(session_id)}/messages", headers=self._headers()
            ),
            context="get_messages",
        )
        self._check_status(resp, context="get_messages")
        return resp.json()

    async def get_runs(self, session_id: str) -> list[dict[str, Any]]:
        resp = await self._send(
            lambda: self._client.get(
                f"/sessions/{_seg(session_id)}/runs", headers=self._headers()
            ),
            context="get_runs",
        )
        self._check_status(resp, context="get_runs")
        return resp.json()

    async def cancel(self, session_id: str) -> dict[str, Any]:
        resp = await self._send(
            lambda: self._client.post(
                f"/sessions/{_seg(session_id)}/cancel", headers=self._headers()
            ),
            context="cancel",
        )
        self._check_status(resp, context="cancel")
        return resp.json()

    async def patch_session(self, session_id: str, *, title: str) -> dict[str, Any]:
        resp = await self._send(
            lambda: self._client.patch(
                f"/sessions/{_seg(session_id)}",
                json={"title": title},
                headers=self._headers(),
            ),
            context="patch_session",
        )
        self._check_status(resp, context="patch_session")
        return resp.json()

    async def delete_session(self, session_id: str) -> bool:
        resp = await self._send(
            lambda: self._client.delete(
                f"/sessions/{_seg(session_id)}", headers=self._headers()
            ),
            context="delete_session",
        )
        if resp.status_code == 404:
            return False
        self._check_status(resp, context="delete_session")
        return resp.status_code == 204

    async def status(self) -> dict[str, Any]:
        resp = await self._send(
            lambda: self._client.get("/status", headers=self._headers()),
            context="status",
        )
        self._check_status(resp, context="status")
        return resp.json()

    async def install_pi_cli(self) -> dict[str, Any]:
        resp = await self._send(
            lambda: self._client.post(
                "/multiagent/pi/install", headers=self._headers(), timeout=310.0
            ),
            context="install_pi_cli",
        )
        self._check_status(resp, context="install_pi_cli")
        return resp.json()

    async def capabilities(self, refresh: bool = False) -> dict[str, Any]:
        params = {"refresh": "true"} if refresh else None
        resp = await self._send(
            lambda: self._client.get("/capabilities", params=params, headers=self._headers()),
            context="capabilities",
        )
        self._check_status(resp, context="capabilities")
        return resp.json()

    async def run_events(self, run_id: str, *, limit: int = 300) -> dict[str, Any]:
        resp = await self._send(
            lambda: self._client.get(
                f"/runs/{_seg(run_id)}/events",
                params={"limit": limit},
                headers=self._headers(),
            ),
            context="run_events",
        )
        self._check_status(resp, context="run_events")
        return resp.json()

    async def memory_stats(self, *, user_id: str | None = None) -> dict[str, Any]:
        params = {"user_id": user_id} if user_id else None
        resp = await self._send(
            lambda: self._client.get(
                "/memory/stats", params=params, headers=self._headers()
            ),
            context="memory_stats",
        )
        self._check_status(resp, context="memory_stats")
        return resp.json()

    async def memory_traces(
        self,
        *,
        user_id: str | None = None,
        q: str | None = None,
        type: str | None = None,
        status: str | None = None,
        layer: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"limit": limit}
        if user_id:
            params["user_id"] = user_id
        if q:
            params["q"] = q
        if type:
            params["type"] = type
        if status:
            params["status"] = status
        if layer:
            params["layer"] = layer
        resp = await self._send(
            lambda: self._client.get(
                "/memory/traces", params=params, headers=self._headers()
            ),
            context="memory_traces",
        )
        self._check_status(resp, context="memory_traces")
        return resp.json()

    async def recall_memory(
        self,
        *,
        q: str,
        user_id: str | None = None,
        top_k: int = 5,
        type: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"q": q, "top_k": top_k}
        if user_id:
            params["user_id"] = user_id
        if type:
            params["type"] = type
        resp = await self._send(
            lambda: self._client.get(
                "/memory/recall", params=params, headers=self._headers()
            ),
            context="recall_memory",
        )
        self._check_status(resp, context="recall_memory")
        return resp.json()

    async def memory_delete(
        self,
        *,
        trace_id: str | None = None,
        user_id: str | None = None,
        preview: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if trace_id is not None:
            params["trace_id"] = trace_id
        if user_id is not None:
            params["user_id"] = user_id
        if preview:
            params["preview"] = "true"
        resp = await self._send(
            lambda: self._client.delete(
                "/memory/traces", params=params, headers=self._headers()
            ),
            context="memory_delete",
        )
        self._check_status(resp, context="memory_delete")
        return resp.json()

    async def create_memory_trace(
        self,
        *,
        content: str,
        type: str = "episodic",
        importance: float = 0.7,
        user_id: str = "default-user",
        thread_id: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "content": content,
            "type": type,
            "importance": importance,
            "user_id": user_id,
        }
        if thread_id is not None:
            body["thread_id"] = thread_id
        resp = await self._send(
            lambda: self._client.post(
                "/memory/traces", json=body, headers=self._headers()
            ),
            context="create_memory_trace",
        )
        self._check_status(resp, context="create_memory_trace")
        return resp.json()

    async def consolidate_memory(
        self,
        *,
        session_id: str | None = None,
        user_id: str | None = None,
        force: bool = True,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"force": force}
        if session_id is not None:
            body["session_id"] = session_id
        if user_id is not None:
            body["user_id"] = user_id
        resp = await self._send(
            lambda: self._client.post(
                "/memory/consolidate", json=body, headers=self._headers()
            ),
            context="consolidate_memory",
        )
        self._check_status(resp, context="consolidate_memory")
        return resp.json()

    async def save_memory_turns(
        self,
        session_id: str,
        *,
        turns: int = 1,
        user_id: str = "default-user",
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "session_id": session_id,
            "turns": turns,
            "user_id": user_id,
        }
        resp = await self._send(
            lambda: self._client.post(
                "/memory/save-turns", json=body, headers=self._headers()
            ),
            context="save_memory_turns",
        )
        self._check_status(resp, context="save_memory_turns")
        return resp.json()

    async def steer(self, session_id: str, *, message: str) -> dict[str, Any]:
        resp = await self._send(
            lambda: self._client.post(
                f"/sessions/{_seg(session_id)}/steer",
                json={"message": message},
                headers=self._headers(),
            ),
            context="steer",
        )
        self._check_status(resp, context="steer")
        return resp.json()

    async def generate_report(
        self, session_id: str, *, topic: str | None = None
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if topic is not None:
            body["topic"] = topic
        resp = await self._send(
            lambda: self._client.post(
                f"/sessions/{_seg(session_id)}/report",
                json=body,
                headers=self._headers(),
            ),
            context="generate_report",
        )
        self._check_status(resp, context="generate_report")
        return resp.json()

    async def list_mcp_servers(self) -> dict[str, Any]:
        resp = await self._send(
            lambda: self._client.get("/mcp/servers", headers=self._headers()),
            context="list_mcp_servers",
        )
        self._check_status(resp, context="list_mcp_servers")
        return resp.json()

    async def add_mcp_server(self, payload: dict[str, Any]) -> dict[str, Any]:
        resp = await self._send(
            lambda: self._client.post(
                "/mcp/servers", json=payload, headers=self._headers()
            ),
            context="add_mcp_server",
        )
        self._check_status(resp, context="add_mcp_server")
        return resp.json()

    async def remove_mcp_server(self, name: str) -> dict[str, Any]:
        resp = await self._send(
            lambda: self._client.delete(
                f"/mcp/servers/{_seg(name)}", headers=self._headers()
            ),
            context="remove_mcp_server",
        )
        self._check_status(resp, context="remove_mcp_server")
        return resp.json()

    async def reload_mcp(self) -> dict[str, Any]:
        resp = await self._send(
            lambda: self._client.post("/mcp/reload", headers=self._headers()),
            context="reload_mcp",
        )
        self._check_status(resp, context="reload_mcp")
        return resp.json()

    async def list_skills(self, *, q: str | None = None) -> dict[str, Any]:
        params = {"q": q} if q else None
        resp = await self._send(
            lambda: self._client.get("/skills", params=params, headers=self._headers()),
            context="list_skills",
        )
        self._check_status(resp, context="list_skills")
        return resp.json()

    async def list_skills_info(self) -> dict[str, Any]:
        resp = await self._send(
            lambda: self._client.get("/skills/info", headers=self._headers()),
            context="list_skills_info",
        )
        self._check_status(resp, context="list_skills_info")
        return resp.json()

    async def get_skill_info(self, name: str) -> dict[str, Any]:
        resp = await self._send(
            lambda: self._client.get(
                f"/skills/{_seg(name)}/info", headers=self._headers()
            ),
            context="get_skill_info",
        )
        self._check_status(resp, context="get_skill_info")
        return resp.json()

    async def evolve_skills(
        self,
        *,
        mode: str = "cycle",
        skill_name: str | None = None,
        pattern: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"mode": mode}
        if skill_name is not None:
            body["skill_name"] = skill_name
        if pattern is not None:
            body["pattern"] = pattern
        resp = await self._send(
            lambda: self._client.post(
                "/skills/evolve", json=body, headers=self._headers()
            ),
            context="evolve_skills",
        )
        self._check_status(resp, context="evolve_skills")
        return resp.json()

    async def download_events_raw(self, run_id: str) -> str:
        resp = await self._send(
            lambda: self._client.get(
                f"/runs/{_seg(run_id)}/events/raw", headers=self._headers()
            ),
            context="download_events_raw",
        )
        self._check_status(resp, context="download_events_raw")
        return resp.text

    async def download_report(self, run_id: str) -> str | None:
        resp = await self._send(
            lambda: self._client.get(
                f"/runs/{_seg(run_id)}/report", headers=self._headers()
            ),
            context="download_report",
        )
        if resp.status_code == 404:
            return None
        self._check_status(resp, context="download_report")
        return resp.text

    async def resume_stream(
        self,
        run_id: str,
        *,
        after_seq: int | None = None,
        last_event_id: str | None = None,
    ) -> AsyncIterator[SSEFrame]:
        """按 `Last-Event-ID` 或 `after_seq` 续传既有 run 的 SSE 事件流。"""
        headers = self._headers({"Accept": "text/event-stream"})
        if last_event_id:
            headers["Last-Event-ID"] = last_event_id
        params = {"after_seq": after_seq} if after_seq is not None else None
        try:
            async with self._client.stream(
                "GET",
                f"/runs/{_seg(run_id)}/stream",
                params=params,
                headers=headers,
            ) as resp:
                if resp.status_code != 200:
                    await resp.aread()
                    self._check_status(resp, context="resume_stream")
                async for frame in _aiter_sse_frames(resp.aiter_lines()):
                    yield frame
        except httpx.TimeoutException as exc:
            raise GatewayTimeoutError(f"resume_stream timed out: {exc}") from exc
        except httpx.HTTPError as exc:
            raise GatewayConnectionError(f"resume_stream failed: {exc}") from exc

    async def stream_execution(
        self,
        session_id: str,
        *,
        message: str,
        endpoint: str = "chat",
        expert_mode: bool | None = None,
        provider: str | None = None,
        model: str | None = None,
        save_artifact: bool | None = None,
        run_id: str | None = None,
        idempotency_key: str | None = None,
        skill_override: list[str] | None = None,
        max_loop_steps: int | None = None,
        reasoning_effort: str | None = None,
        context_window: int | None = None,
        subagent_dispatch: dict[str, Any] | None = None,
        specialist_override: str | None = None,
        auto_resume: bool = True,
        max_resume_attempts: int = 2,
    ) -> AsyncIterator[SSEFrame]:
        """异步消费 `/sessions/{id}/chat` 或 `/research` SSE 流，支持断线自动续传。"""
        payload: dict[str, Any] = {"message": message}
        for key, value in (
            ("expert_mode", expert_mode),
            ("provider", provider),
            ("model", model),
            ("save_artifact", save_artifact),
            ("run_id", run_id),
            ("idempotency_key", idempotency_key),
            ("skill_override", skill_override),
            ("max_loop_steps", max_loop_steps),
            ("reasoning_effort", reasoning_effort),
            ("context_window", context_window),
            ("subagent_dispatch", subagent_dispatch),
            ("specialist_override", specialist_override),
        ):
            if value is not None:
                payload[key] = value

        resolved_run_id = run_id or ""
        last_event_id: str | None = None
        seen_valid_terminal = False
        seen_truncated = False

        try:
            async with self._client.stream(
                "POST",
                f"/sessions/{_seg(session_id)}/{_seg(endpoint)}",
                json=payload,
                headers=self._headers({"Accept": "text/event-stream"}),
            ) as resp:
                if resp.status_code != 200:
                    await resp.aread()
                    self._check_status(resp, context=f"session_{endpoint}")
                header_run_id = resp.headers.get("X-Run-Id")
                if header_run_id:
                    resolved_run_id = header_run_id
                async for frame in _aiter_sse_frames(resp.aiter_lines()):
                    if not resolved_run_id and frame.data.get("run_id"):
                        resolved_run_id = str(frame.data["run_id"])
                    if frame.event_id:
                        last_event_id = frame.event_id
                    if frame.event in _VALID_TERMINAL_SSE_EVENTS:
                        seen_valid_terminal = True
                    elif frame.event == _SNAPSHOT_REQUIRED_SSE_EVENT:
                        seen_truncated = True
                    yield frame
        except httpx.TimeoutException as exc:
            if seen_valid_terminal:
                raise GatewayTimeoutError(
                    f"SSE connection timeout after terminal event: {exc}"
                ) from exc
            if seen_truncated or not auto_resume or not resolved_run_id:
                raise GatewayTimeoutError(f"SSE stream timed out: {exc}") from exc
        except httpx.HTTPError as exc:
            if seen_valid_terminal:
                raise GatewayConnectionError(
                    f"SSE connection error after terminal event: {exc}"
                ) from exc
            if seen_truncated or not auto_resume or not resolved_run_id:
                raise GatewayConnectionError(f"SSE stream failed: {exc}") from exc

        # 仅当未收到有效终态且未收到 buffer_truncated 时才按 Last-Event-ID 续传
        attempts = 0
        while (
            auto_resume
            and not seen_valid_terminal
            and not seen_truncated
            and resolved_run_id
            and attempts < max_resume_attempts
        ):
            attempts += 1
            try:
                async for frame in self.resume_stream(
                    resolved_run_id, last_event_id=last_event_id
                ):
                    if frame.event_id:
                        last_event_id = frame.event_id
                    if frame.event in _VALID_TERMINAL_SSE_EVENTS:
                        seen_valid_terminal = True
                    elif frame.event == _SNAPSHOT_REQUIRED_SSE_EVENT:
                        seen_truncated = True
                    yield frame
            except GatewayConnectionError as exc:
                if seen_valid_terminal:
                    raise GatewayConnectionError(
                        f"SSE connection error after terminal event during resume: {exc}"
                    ) from exc
                if attempts >= max_resume_attempts:
                    raise

        # 绝不静默吞掉非终态提前结束或续传耗尽
        if not seen_valid_terminal and not seen_truncated:
            raise GatewayStreamIncompleteError(
                f"SSE stream ended without terminal event (run_id={resolved_run_id or 'unknown'}, "
                f"attempts={attempts}, last_event_id={last_event_id})",
                run_id=resolved_run_id or None,
                last_event_id=last_event_id,
                attempts=attempts,
            )

    def stream_chat(
        self, session_id: str, *, message: str, **kwargs: Any
    ) -> AsyncIterator[SSEFrame]:
        return self.stream_execution(session_id, message=message, endpoint="chat", **kwargs)

    def stream_research(
        self, session_id: str, *, message: str, **kwargs: Any
    ) -> AsyncIterator[SSEFrame]:
        return self.stream_execution(session_id, message=message, endpoint="research", **kwargs)
