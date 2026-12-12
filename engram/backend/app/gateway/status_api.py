"""Run 事件时间线 + 客户端状态端点 — GET /runs/{id}/events、GET /status。

gateway-client-api / 运行事件与状态（design.md 决策 7）：
- 事件来自持久运行日志（RunJournal JSONL，磁盘），不是内存
- 终态来自运行记录（PGRunStore 优先，进程内 RunManager 兜底）
- 状态 = RuntimeStatus（模型/模式/Skill/MCP/Sandbox 可用情况，无密钥）

路径解析（run_id → events.jsonl）：
- 网关 run：`<logs_root>/<run_id>/events.jsonl`（create_run 未传 thread_dir）
- CLI/带 thread_dir 的 run：`<logs_root>/threads/<thread_id>/runs/<run_id>/events.jsonl`
  （thread_id 从运行记录取）

404：run 无记录也无日志；503：runtime 未就绪。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import PlainTextResponse

from engram.backend.app.gateway.views import (
    RunEventView,
    RuntimeStatus,
    run_event_view_from,
    runtime_status_from_runtime,
)

logger = logging.getLogger(__name__)

_CAPABILITIES_CACHE_TTL = 20.0


def _logs_root(app) -> Path | None:
    runtime = getattr(app.state, "runtime", None)
    if runtime is None:
        return None
    config = getattr(runtime, "config", None)
    runtime_cfg = getattr(config, "runtime", None) if config is not None else None
    logs_root = getattr(runtime_cfg, "logs_root", None) if runtime_cfg is not None else None
    return Path(str(logs_root)) if logs_root else None


def _thread_id_of_run(app, run_id: str) -> str | None:
    """运行记录的 thread_id：PGRunStore 优先，进程内 RunManager 兜底。"""
    store = getattr(app.state, "run_store", None)
    if store is not None:
        try:
            record = store.get_run(run_id)
            if record is not None:
                return record.get("thread_id")
        except Exception:
            logger.warning(
                "RunStore lookup failed for run %s; falling back to RunManager",
                run_id,
                exc_info=True,
            )
    runtime = getattr(app.state, "runtime", None)
    if runtime is not None:
        rec = runtime.run_manager.get_run(run_id)
        if rec is not None:
            return rec.thread_id
    return None


def _status_of_run(app, run_id: str) -> str | None:
    store = getattr(app.state, "run_store", None)
    if store is not None:
        try:
            record = store.get_run(run_id)
            if record is not None:
                return record.get("status")
        except Exception:
            logger.warning(
                "RunStore lookup failed for run %s; falling back to RunManager",
                run_id,
                exc_info=True,
            )
    runtime = getattr(app.state, "runtime", None)
    if runtime is not None:
        rec = runtime.run_manager.get_run(run_id)
        if rec is not None:
            status = getattr(rec, "status", None)
            return getattr(status, "value", str(status)) if status is not None else None
    return None


def _events_path(app, run_id: str) -> Path | None:
    logs_root = _logs_root(app)
    if logs_root is None:
        return None
    candidates = [logs_root / run_id / "events.jsonl"]
    thread_id = _thread_id_of_run(app, run_id)
    if thread_id:
        candidates.append(
            logs_root / "threads" / thread_id / "runs" / run_id / "events.jsonl"
        )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def mount_status_routes(app: FastAPI) -> None:
    """Run 事件 + 状态端点挂载（main.create_app 内调用）。"""
    app.state.capabilities_cache_lock = threading.Lock()
    app.state.capabilities_cache = None

    @app.get("/sessions/{session_id}/runs")
    def list_runs(session_id: str) -> list[dict]:
        """会话运行历史（thread_id 维度，TUI Ctrl+O 时间线数据源）。

        只读 PGRunStore 投影；未配 PG（ENGRAM_RUNS_PG_DSN / checkpoint DSN）
        时 503，session 不存在时 404。
        """
        store = getattr(app.state, "run_store", None)
        if store is None:
            raise HTTPException(
                status_code=503, detail="run history requires PG (ENGRAM_RUNS_PG_DSN)"
            )
        record = app.state.session_registry.get(session_id)
        if record is None:
            raise HTTPException(status_code=404, detail="session not found")
        return store.list_by_thread(record.thread_id)

    @app.get("/runs/{run_id}/events")
    def read_run_events(
        run_id: str,
        limit: int = Query(default=200, ge=1, le=2000),
        offset: int = Query(default=0, ge=0),
        format: str = Query(default="json"),
    ):
        if getattr(app.state, "runtime", None) is None:
            raise HTTPException(status_code=503, detail="agent runtime not ready")

        events_path = _events_path(app, run_id)
        status = _status_of_run(app, run_id)
        if events_path is None and status is None:
            raise HTTPException(status_code=404, detail="run not found")

        if format == "jsonl":
            raw_text = ""
            if events_path is not None:
                try:
                    raw_text = events_path.read_text(encoding="utf-8")
                except OSError as exc:
                    logger.exception("read raw run events failed (run %s)", run_id)
                    raise HTTPException(
                        status_code=503, detail="run journal unreadable"
                    ) from exc
            return PlainTextResponse(
                content=raw_text,
                media_type="application/x-ndjson; charset=utf-8",
                headers={"X-Events-Path": str(events_path) if events_path else ""},
            )

        events: list[RunEventView] = []
        if events_path is not None:
            try:
                text = events_path.read_text(encoding="utf-8")
            except OSError as exc:
                logger.exception("read run events failed (run %s)", run_id)
                raise HTTPException(
                    status_code=503, detail="run journal unreadable"
                ) from exc
            # RunJournal 落盘格式：json.dumps(..., indent=2) + "\n\n" 分隔
            # （多行 pretty JSON，空行分条）——不是每行一条 JSON
            for block in text.split("\n\n"):
                block = block.strip()
                if not block:
                    continue
                try:
                    raw = json.loads(block)
                except ValueError:
                    continue  # 损坏块跳过（journal append 期间的半条）
                events.append(run_event_view_from(_as_run_event(raw)))
            events = events[offset: offset + limit]

        return {"run_id": run_id, "status": status, "events": [e.model_dump() for e in events]}

    @app.get("/runs/{run_id}/events/raw")
    def read_run_events_raw(run_id: str) -> PlainTextResponse:
        """返回原始 events.jsonl 文本，供远程 `engram run` 本地落盘。"""
        if getattr(app.state, "runtime", None) is None:
            raise HTTPException(status_code=503, detail="agent runtime not ready")
        events_path = _events_path(app, run_id)
        status = _status_of_run(app, run_id)
        if events_path is None and status is None:
            raise HTTPException(status_code=404, detail="run not found")
        raw_text = ""
        if events_path is not None:
            try:
                raw_text = events_path.read_text(encoding="utf-8")
            except OSError as exc:
                logger.exception("read raw run events failed (run %s)", run_id)
                raise HTTPException(
                    status_code=503, detail="run journal unreadable"
                ) from exc
        return PlainTextResponse(
            content=raw_text,
            media_type="application/x-ndjson; charset=utf-8",
            headers={"X-Events-Path": str(events_path) if events_path else ""},
        )

    @app.get("/status", response_model=RuntimeStatus)
    def read_status() -> RuntimeStatus:
        runtime = getattr(app.state, "runtime", None)
        if runtime is None:
            raise HTTPException(status_code=503, detail="agent runtime not ready")
        return runtime_status_from_runtime(runtime)

    @app.post("/multiagent/pi/install")
    def install_pi_cli() -> dict:
        """Install Pi CLI inside the Gateway environment and reload Pi specialist."""
        runtime = getattr(app.state, "runtime", None)
        if runtime is None:
            raise HTTPException(status_code=503, detail="agent runtime not ready")

        from engram.backend.agents.multiagent.installer.pi_installer import (
            PiInstaller,
        )

        res = PiInstaller(auto_install=False).install_sync(timeout=300)
        enabled = False
        reason = ""
        if res.ok:
            ma_setup = getattr(runtime, "multiagent_setup", None)
            ma_cfg = getattr(runtime, "multiagent_config", None)
            reg = getattr(ma_setup, "specialist_registry", None) if ma_setup is not None else None
            if ma_setup is not None and reg is not None and "pi" not in reg and ma_cfg is not None:
                try:
                    from engram.backend.agents.multiagent.bootstrap import _load_specialist
                    from engram.backend.agents.multiagent.tools import make_specialist_tool

                    cap_reg = getattr(runtime, "capability_registry", None)
                    sb_provider = getattr(cap_reg, "sandbox_provider", None) if cap_reg else None
                    loaded = _load_specialist("pi", ma_cfg, sandbox_provider=sb_provider)
                    if loaded is not None:
                        spec, cs, rs = loaded
                        reg.register(spec)
                        pi_tool = make_specialist_tool(
                            "pi",
                            spec,
                            cs,
                            rs,
                            max_steps=ma_cfg.max_steps,
                            timeout_seconds=ma_cfg.timeout_seconds,
                            allow_from_subagent=True,
                        )
                        new_tools = (*ma_setup.specialist_tools, pi_tool)
                        object.__setattr__(ma_setup, "specialist_tools", new_tools)
                        if hasattr(runtime, "rebuild_leader_agent"):
                            app.state.runtime = runtime.rebuild_leader_agent()
                        enabled = True
                    else:
                        reason = "pi_credential_missing"
                except Exception as exc:
                    reason = str(exc)
            elif reg is not None and "pi" in reg:
                enabled = True
        return {
            "ok": res.ok,
            "executable": res.executable,
            "version": res.version,
            "error": res.error,
            "enabled": enabled,
            "reason": reason,
        }

    @app.get("/capabilities")
    def read_capabilities(refresh: bool = Query(default=False)) -> dict:
        """能力三态矩阵 + 连通性（engram doctor 同源，只读、无密钥）。

        与 CLI doctor / TUI Ctrl+U 消费同一份 DoctorReport——Web 只做展示。
        带短 TTL 缓存（_CAPABILITIES_CACHE_TTL=20s），传 ?refresh=true 可强制刷新。
        """
        lock = getattr(app.state, "capabilities_cache_lock", None)
        if lock is None:
            lock = threading.Lock()
            app.state.capabilities_cache_lock = lock

        with lock:
            if not refresh:
                cached = getattr(app.state, "capabilities_cache", None)
                if cached is not None:
                    cached_at, cached_payload = cached
                    if (time.monotonic() - cached_at) < _CAPABILITIES_CACHE_TTL:
                        return dict(cached_payload)

            from engram.backend.app.cli.doctor import build_report

            project_root = Path(__file__).resolve().parents[4]
            try:
                report = build_report(project_root)
            except Exception as exc:  # noqa: BLE001 - 端点绝不 500 裸栈
                logger.exception("capabilities report failed")
                raise HTTPException(status_code=503, detail=f"probe failed: {exc}") from exc
            payload = report.to_dict()
            payload["has_broken"] = report.has_broken
            app.state.capabilities_cache = (time.monotonic(), dict(payload))
            return payload


class _AsRunEvent:
    """JSONL 行 → RunEvent 形态鸭子（run_event_view_from 读属性）。"""

    __slots__ = ("event_id", "run_id", "event_type", "payload", "created_at")

    def __init__(self, raw: dict) -> None:
        self.event_id = str(raw.get("event_id") or raw.get("id") or "")
        self.run_id = str(raw.get("run_id") or "")
        self.event_type = str(raw.get("event_type") or raw.get("type") or "")
        self.payload = raw.get("payload") or {}
        self.created_at = raw.get("created_at") or raw.get("timestamp")


def _as_run_event(raw: dict) -> _AsRunEvent:
    return _AsRunEvent(raw)
