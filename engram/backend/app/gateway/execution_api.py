"""Gateway 最小执行面与恢复查询端点（Phase 1 原型）。

端点：
- POST /sessions/{session_id}/chat        — SSE 对话流（支持 idempotency_key 与请求级参数）
- POST /sessions/{session_id}/research    — SSE 深度研究流（默认 expert_mode=True, save_artifact=True）
- POST /sessions/{session_id}/cancel      — 取消活跃 run（per-run 终态原子锁）
- GET  /runs/{run_id}/stream              — 按 Last-Event-ID / ?after_seq= 断线续传
- GET  /sessions/{session_id}/messages    — 从 Checkpointer 回放历史消息
- GET  /runs/{run_id}/report              — 读取持久化最终报告（支持远程下载）
- POST /internal/shutdown                 — 优雅停机触发（由 GatewaySupervisor 带 Token 调用）
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from langchain_core.runnables import RunnableConfig
from pydantic import BaseModel, Field

from engram.backend.agents.multiagent.runtimes.subagent_runtime import (
    subagent_execution_context,
)
from engram.backend.agents.runtime.checkpointer import get_checkpointer
from engram.backend.app.gateway.stream_buffer import (
    RunAlreadyActiveError,
    RunExecutionRegistry,
    format_control_sse,
    parse_last_event_id,
)
from engram.backend.app.gateway.views import is_ui_visible_message, message_view_from
from engram.backend.app.services.stream_service import EngramStreamClient

logger = logging.getLogger(__name__)


class ExecutionRequest(BaseModel):
    """POST /sessions/{id}/chat 与 /research 统一请求体。"""

    message: str = Field(default="")
    question: str | None = Field(default=None)
    idempotency_key: str | None = Field(default=None)
    expert_mode: bool | None = Field(default=None)
    provider: str | None = Field(default=None)
    model: str | None = Field(default=None)
    save_artifact: bool | None = Field(default=None)
    run_id: str | None = Field(default=None)
    # 请求级运行参数（Phase 2：复用 stream_knobs.py，绝不篡改全局默认）
    skill_override: list[str] | None = Field(default=None)
    max_loop_steps: int | None = Field(default=None, ge=1)
    reasoning_effort: str | None = Field(default=None)
    context_window: int | None = Field(default=None, ge=1)
    subagent_dispatch: dict[str, Any] | None = Field(default=None)
    specialist_override: str | None = Field(default=None)

    def resolved_prompt(self) -> str:
        text = (self.message or self.question or "").strip()
        return text

    def runtime_knobs(self) -> dict[str, Any]:
        return {
            "skill_override": list(self.skill_override or []),
            "max_loop_steps": self.max_loop_steps,
            "reasoning_effort": self.reasoning_effort,
            "context_window": self.context_window,
            "subagent_dispatch": self.subagent_dispatch,
            "specialist_override": self.specialist_override,
        }


class SteerRequest(BaseModel):
    """POST /sessions/{id}/steer 请求体。"""

    message: str = Field(default="")


class ReportRequest(BaseModel):
    """POST /sessions/{id}/report 请求体。"""

    topic: str | None = Field(default=None)


def _build_request_runtime(
    base_runtime: Any,
    *,
    expert_mode: bool | None,
    provider: str | None,
    model: str | None,
) -> Any:
    """按单次请求参数构造隔离执行视图，绝不修改 app.state.runtime 全局配置。"""
    rt = base_runtime
    if provider is not None and hasattr(rt, "switch_model"):
        rt = rt.switch_model(provider, model)
    elif model is not None and hasattr(rt, "switch_model"):
        # 仅传 model 时尝试沿用默认/环境 provider；若无法解析则走 configurable 覆盖
        import os

        env_provider = os.environ.get("ENGRAM_PROVIDER", "").strip()
        if env_provider:
            rt = rt.switch_model(env_provider, model)
    if expert_mode is not None and hasattr(rt, "switch_expert_mode"):
        current_cfg = getattr(getattr(rt, "config", None), "runtime", None)
        current_mode = getattr(current_cfg, "expert_mode", None)
        if current_mode is not None and bool(current_mode) != bool(expert_mode):
            try:
                rt = rt.switch_expert_mode(bool(expert_mode), update_holder=False)
            except TypeError:
                rt = rt.switch_expert_mode(bool(expert_mode))
    return rt


def _build_graph_config(
    runtime: Any,
    run_context: Any,
    *,
    expert_mode: bool | None,
    model: str | None,
    user_id: str | None = None,
    knobs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from engram.backend.app.gateway.stream_knobs import apply_stream_knobs

    rc = getattr(getattr(run_context, "config", None), "runtime", None)
    effective_expert = (
        bool(expert_mode)
        if expert_mode is not None
        else bool(getattr(rc, "expert_mode", False))
    )
    default_loop_steps = int(getattr(rc, "max_loop_steps", 20) or 20)
    multiplier = int(getattr(rc, "graph_node_multiplier", 4) or 4)
    configurable: dict[str, Any] = {
        "expert_mode": effective_expert,
        "run_id": run_context.run_id,
        "thread_id": run_context.thread_id,
        "journal": run_context.journal,
        "output_dir": str(run_context.output_dir),
        "plan_enabled": bool(getattr(rc, "plan_enabled", False)),
        "timezone": str(getattr(rc, "timezone", "Asia/Shanghai")),
        "model": model or getattr(runtime, "researcher_model_name", None),
    }
    if user_id:
        configurable["user_id"] = user_id
    knob_loop = apply_stream_knobs(configurable, knobs or {})
    effective_steps = knob_loop if knob_loop else default_loop_steps
    configurable["max_loop_steps"] = effective_steps
    return {
        "configurable": configurable,
        "recursion_limit": effective_steps * multiplier,
    }


def _find_report_path(app: FastAPI, run_id: str) -> Path | None:
    """按优先级查找 run 的报告文件：RunStore -> ActiveRun -> 磁盘约定目录。"""
    store = getattr(app.state, "run_store", None)
    thread_id: str | None = None
    if store is not None:
        try:
            rec = store.get_run(run_id)
            if rec is not None:
                thread_id = rec.get("thread_id")
                rp = rec.get("report_path")
                if rp and Path(rp).is_file():
                    return Path(rp)
        except Exception:
            logger.warning(
                "RunStore lookup failed for run %s; falling back to active registry/disk",
                run_id,
                exc_info=True,
            )

    exec_registry: RunExecutionRegistry | None = getattr(
        app.state, "execution_registry", None
    )
    if exec_registry is not None:
        active = exec_registry.get_run(run_id)
        if active is not None:
            thread_id = thread_id or active.thread_id
            if active.report_path and Path(active.report_path).is_file():
                return Path(active.report_path)

    runtime = getattr(app.state, "runtime", None)
    if runtime is not None:
        cfg = getattr(runtime, "config", None)
        rc = getattr(cfg, "runtime", None) if cfg is not None else None
        logs_root = getattr(rc, "logs_root", None) if rc is not None else None
        if logs_root:
            root = Path(str(logs_root))
            candidates = [root / run_id / "final_report.md"]
            if thread_id:
                candidates.append(
                    root / "threads" / thread_id / "runs" / run_id / "final_report.md"
                )
            for candidate in candidates:
                if candidate.is_file():
                    return candidate
    return None


def _persist_report_if_needed(
    *,
    output_dir: Path,
    final_report: str,
    save_artifact: bool,
) -> str | None:
    if not save_artifact:
        return None
    existing = output_dir / "final_report.md"
    if existing.is_file():
        return str(existing)
    output_dir.mkdir(parents=True, exist_ok=True)
    existing.write_text(final_report, encoding="utf-8")
    return str(existing)


async def _load_thread_messages(app: FastAPI, thread_id: str) -> list[Any]:
    """从 graph 或全局 Checkpointer 读取指定 thread_id 的历史消息列表。"""
    config: RunnableConfig = {"configurable": {"thread_id": thread_id}}
    runtime = getattr(app.state, "runtime", None)
    leader = getattr(runtime, "leader_agent", None) if runtime is not None else None
    graph = getattr(leader, "graph", None) if leader is not None else None

    if graph is not None and hasattr(graph, "aget_state"):
        try:
            snap = await graph.aget_state(config)
            values = getattr(snap, "values", None) or {}
            if isinstance(values, dict) and values.get("messages"):
                return list(values["messages"])
        except Exception as exc:
            logger.debug("graph.aget_state failed for %s: %s", thread_id, exc)

    cp = get_checkpointer()
    if cp is not None and hasattr(cp, "aget_tuple"):
        try:
            tup = await cp.aget_tuple(config)
            if tup is not None:
                checkpoint = getattr(tup, "checkpoint", None) or {}
                channel_values = checkpoint.get("channel_values", {}) if isinstance(checkpoint, dict) else {}
                msgs = channel_values.get("messages", [])
                if msgs:
                    return list(msgs)
        except Exception as exc:
            logger.debug("checkpointer.aget_tuple failed for %s: %s", thread_id, exc)
    return []


async def _run_direct_pi_dispatch(
    *,
    req_runtime: Any,
    graph: Any,
    graph_cfg: dict[str, Any],
    thread_id: str,
    prompt: str,
    active: Any,
) -> str:
    """Deterministic `/pi <task>` direct dispatch bypassing LLM soft-directive guessing."""
    import contextvars
    import inspect

    from langchain_core.messages import AIMessage, HumanMessage

    from engram.backend.agents.multiagent.summarizers.result.pi_result_summarizer import (
        PiResultSummarizer,
    )
    from engram.backend.agents.multiagent.types import SpecialistRequest
    from engram.backend.agents.sandbox.integration.context import (
        get_sandbox_id,
        set_sandbox_id,
    )

    ma_setup = getattr(req_runtime, "multiagent_setup", None)
    spec_reg = getattr(ma_setup, "specialist_registry", None) if ma_setup is not None else None
    pi_spec = spec_reg.get("pi") if (spec_reg is not None and "pi" in spec_reg) else None
    if pi_spec is None:
        raise RuntimeError(
            "Pi specialist is not enabled on Gateway; run `/pi` to inspect diagnostics "
            "or install Pi CLI in Gateway / Settings (Ctrl+B)."
        )

    cap_reg = getattr(req_runtime, "capability_registry", None)
    sb_provider = getattr(cap_reg, "sandbox_provider", None) if cap_reg is not None else None
    sandbox_id = get_sandbox_id()
    if sandbox_id is not None and sb_provider is not None:
        get_fn = getattr(sb_provider, "get", None)
        if callable(get_fn) and get_fn(sandbox_id) is None:
            sandbox_id = None
            set_sandbox_id(None)
    if sandbox_id is None and sb_provider is not None:
        acquire_async = getattr(sb_provider, "acquire_async", None)
        if inspect.iscoroutinefunction(acquire_async):
            sandbox_id = await acquire_async(thread_id)
        else:
            sandbox_id = await asyncio.to_thread(sb_provider.acquire, thread_id)
        set_sandbox_id(sandbox_id)
        active.buffer.append("sandbox_update", {"type": "sandbox_update", "content": sandbox_id})

    ma_cfg = getattr(req_runtime, "multiagent_config", None)
    timeout_s = int(getattr(ma_cfg, "timeout_seconds", 600) or 600)
    max_steps = int(getattr(ma_cfg, "max_steps", 50) or 50)
    req = SpecialistRequest(
        goal=prompt,
        success_criteria="Complete the task accurately and report evidence/files.",
        context_summary="",
        sandbox_id=sandbox_id,
        artifacts_path=None,
        max_steps=max_steps,
        timeout_seconds=timeout_s,
    )

    ainvoke_fn = getattr(pi_spec, "ainvoke", None)
    if inspect.iscoroutinefunction(ainvoke_fn):
        raw = await ainvoke_fn(req)
    else:
        ctx = contextvars.copy_context()
        raw = await asyncio.to_thread(ctx.run, pi_spec.invoke, req)

    summary_res = PiResultSummarizer().summarize(
        raw.raw_output,
        list(raw.artifacts),
        prompt,
        req.success_criteria,
    )
    final_text = (raw.raw_output or summary_res.summary or "").strip()
    if raw.artifacts:
        paths = "\n".join(f"- `{a.path}`" for a in raw.artifacts)
        if paths not in final_text:
            final_text = f"{final_text}\n\n### Files Changed\n{paths}".strip()

    if graph is not None and hasattr(graph, "aupdate_state"):
        try:
            await graph.aupdate_state(
                graph_cfg,
                {
                    "messages": [
                        HumanMessage(content=prompt),
                        AIMessage(content=final_text),
                    ]
                },
            )
        except Exception:
            logger.debug("Failed to persist direct /pi turn into graph state", exc_info=True)
    return final_text


def mount_execution_routes(app: FastAPI) -> None:
    """挂载 Phase 1 最小执行面、断线恢复、历史消息、报告与优雅停机端点。"""

    if not hasattr(app.state, "execution_registry") or app.state.execution_registry is None:
        app.state.execution_registry = RunExecutionRegistry()

    async def _start_or_attach_stream(
        session_id: str,
        payload: ExecutionRequest,
        *,
        default_expert_mode: bool | None,
        default_save_artifact: bool,
        last_event_id: str | None = None,
    ):
        runtime = getattr(app.state, "runtime", None)
        if runtime is None:
            raise HTTPException(status_code=503, detail="agent runtime not ready")

        session = app.state.session_registry.get(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="session not found")

        prompt = payload.resolved_prompt()
        if not prompt:
            raise HTTPException(status_code=400, detail="message must be non-empty")

        exec_registry: RunExecutionRegistry = app.state.execution_registry
        try:
            existing = exec_registry.check_or_attach(
                session_id, idempotency_key=payload.idempotency_key,
            )
        except RunAlreadyActiveError as exc:
            return JSONResponse(
                status_code=409,
                content={
                    "detail": "session already has an active run",
                    "code": "run_already_active",
                    "run_id": exc.active_run_id,
                },
            )

        if existing is not None:
            after_seq = parse_last_event_id(last_event_id, expected_run_id=existing.run_id)
            return StreamingResponse(
                existing.buffer.subscribe(after_seq=after_seq),
                media_type="text/event-stream",
                headers={
                    "X-Run-Id": existing.run_id,
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                },
            )

        effective_expert = (
            payload.expert_mode
            if payload.expert_mode is not None
            else default_expert_mode
        )
        effective_save_artifact = (
            payload.save_artifact
            if payload.save_artifact is not None
            else default_save_artifact
        )

        # 按单次请求隔离执行视图，绝不修改 app.state.runtime
        try:
            req_runtime = await asyncio.to_thread(
                _build_request_runtime,
                runtime,
                expert_mode=effective_expert,
                provider=payload.provider,
                model=payload.model,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"invalid request parameters: {exc}") from exc

        run_manager = getattr(req_runtime, "run_manager", None) or runtime.run_manager
        run_context = await asyncio.to_thread(
            run_manager.create_run,
            thread_id=session.thread_id,
            user_id=session.user_id,
            run_id=payload.run_id,
            session_id=session_id,
            model_name=payload.model or getattr(req_runtime, "researcher_model_name", None),
        )
        await asyncio.to_thread(run_manager.mark_running, run_context.run_id)

        active = exec_registry.register(
            run_id=run_context.run_id,
            session_id=session_id,
            thread_id=session.thread_id,
            idempotency_key=payload.idempotency_key,
            events_path=str(run_context.events_path),
        )
        rc = getattr(getattr(run_context, "config", None), "runtime", None)
        default_loop_steps = int(getattr(rc, "max_loop_steps", 20) or 20)
        effective_steps = (
            int(payload.max_loop_steps) if payload.max_loop_steps else default_loop_steps
        )
        active.buffer.append(
            "run_started",
            {
                "session_id": session_id,
                "thread_id": session.thread_id,
                "events_path": str(run_context.events_path),
                "expert_mode": effective_expert,
                "provider": payload.provider,
                "model": payload.model,
                "max_loop_steps": effective_steps,
            },
        )

        async def _execute_run() -> None:
            answer_parts: list[str] = []
            try:
                graph = req_runtime.leader_agent.graph
                graph_cfg = _build_graph_config(
                    req_runtime,
                    run_context,
                    expert_mode=effective_expert,
                    model=payload.model,
                    user_id=session.user_id,
                    knobs=payload.runtime_knobs(),
                )
                stream_client = EngramStreamClient(graph=graph, config=graph_cfg)
                loop = asyncio.get_running_loop()

                def _emit_subagent_progress(event_payload: dict[str, Any]) -> None:
                    ev_type = str(event_payload.get("type") or "subagent_progress")
                    data = {**event_payload, "run_id": active.run_id}
                    try:
                        loop.call_soon_threadsafe(active.buffer.append, ev_type, data)
                    except RuntimeError:
                        pass

                max_concurrent_override: int | None = None
                if (
                    isinstance(payload.subagent_dispatch, dict)
                    and payload.subagent_dispatch.get("mode") == "count"
                ):
                    raw_count = payload.subagent_dispatch.get("count")
                    if isinstance(raw_count, int) and not isinstance(raw_count, bool):
                        max_concurrent_override = max(1, min(5, raw_count))

                with subagent_execution_context(
                    cancel_event=active.thread_cancel_event,
                    emit_progress=_emit_subagent_progress,
                    max_concurrent=max_concurrent_override,
                ):
                    if payload.specialist_override == "pi":
                        direct_answer = await _run_direct_pi_dispatch(
                            req_runtime=req_runtime,
                            graph=graph,
                            graph_cfg=graph_cfg,
                            thread_id=session.thread_id,
                            prompt=prompt,
                            active=active,
                        )
                        if direct_answer:
                            answer_parts.append(direct_answer)
                            active.buffer.append("answer", {
                                "type": "answer",
                                "content": direct_answer,
                                "tool_name": None,
                                "tool_args": None,
                                "tool_result": None,
                                "msg_id": f"pi-{active.run_id}",
                            })
                    else:
                        async for ev in stream_client.stream(prompt):
                            if active.cancel_event.is_set() or not active.is_active:
                                break
                            ev_type = str(ev.get("type") or "message")
                            if ev_type == "done":
                                continue
                            if ev_type == "answer" and ev.get("content"):
                                answer_parts.append(str(ev["content"]))
                            active.buffer.append(ev_type, dict(ev))

                if active.cancel_event.is_set() or not active.is_active:
                    await exec_registry.finalize(
                        active,
                        status="cancelled",
                        on_commit=lambda: run_manager.mark_cancelled(
                            run_context.run_id, reason="cancelled",
                        ),
                        terminal_event_type="cancelled",
                        terminal_payload={"reason": "cancelled"},
                    )
                    return

                final_report = "".join(answer_parts)
                active.final_report = final_report
                report_path = _persist_report_if_needed(
                    output_dir=run_context.output_dir,
                    final_report=final_report,
                    save_artifact=effective_save_artifact,
                )
                active.report_path = report_path

                await exec_registry.finalize(
                    active,
                    status="success",
                    on_commit=lambda: run_manager.mark_success(
                        run_context.run_id, report_path=report_path,
                    ),
                    terminal_event_type="done",
                    terminal_payload={
                        "content": final_report,
                        "final_report": final_report,
                        "events_path": str(run_context.events_path),
                        "report_path": report_path,
                    },
                )
            except asyncio.CancelledError:
                await exec_registry.finalize(
                    active,
                    status="cancelled",
                    on_commit=lambda: run_manager.mark_cancelled(
                        run_context.run_id, reason="cancelled",
                    ),
                    terminal_event_type="cancelled",
                    terminal_payload={"reason": "cancelled"},
                )
                raise
            except Exception as exc:  # noqa: BLE001
                logger.exception("Gateway run %s failed", run_context.run_id)
                err_msg = str(exc) or type(exc).__name__
                await exec_registry.finalize(
                    active,
                    status="error",
                    on_commit=lambda: run_manager.mark_failed(
                        run_context.run_id, err_msg,
                    ),
                    terminal_event_type="error",
                    terminal_payload={"error": err_msg},
                )

        active.task = asyncio.create_task(_execute_run(), name=f"engram-run-{active.run_id}")

        return StreamingResponse(
            active.buffer.subscribe(after_seq=0),
            media_type="text/event-stream",
            headers={
                "X-Run-Id": active.run_id,
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
            },
        )

    @app.post("/sessions/{session_id}/chat")
    async def session_chat(
        session_id: str,
        payload: ExecutionRequest,
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    ):
        return await _start_or_attach_stream(
            session_id,
            payload,
            default_expert_mode=None,
            default_save_artifact=False,
            last_event_id=last_event_id,
        )

    @app.post("/sessions/{session_id}/research")
    async def session_research(
        session_id: str,
        payload: ExecutionRequest,
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    ):
        return await _start_or_attach_stream(
            session_id,
            payload,
            default_expert_mode=True,
            default_save_artifact=True,
            last_event_id=last_event_id,
        )

    @app.post("/sessions/{session_id}/cancel")
    async def cancel_session_run(session_id: str) -> dict[str, Any]:
        session = app.state.session_registry.get(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="session not found")

        exec_registry: RunExecutionRegistry = app.state.execution_registry
        active = exec_registry.get_active_for_session(session_id)
        if active is None:
            return {
                "cancelled": False,
                "session_id": session_id,
                "run_id": None,
                "status": "idle",
            }

        active.cancel_event.set()
        active.thread_cancel_event.set()
        runtime = getattr(app.state, "runtime", None)
        run_manager = getattr(runtime, "run_manager", None)

        def _commit_cancel() -> None:
            if run_manager is not None:
                run_manager.mark_cancelled(active.run_id, reason="user_cancelled")

        won = await exec_registry.finalize(
            active,
            status="cancelled",
            on_commit=_commit_cancel,
            terminal_event_type="cancelled",
            terminal_payload={"reason": "user_cancelled"},
        )
        if active.task is not None and not active.task.done():
            active.task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(active.task), timeout=0.5)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
        return {
            "cancelled": won,
            "session_id": session_id,
            "run_id": active.run_id,
            "status": active.terminal_status,
        }

    @app.post("/sessions/{session_id}/steer")
    async def steer_session_run(
        session_id: str,
        payload: SteerRequest,
    ) -> dict[str, Any]:
        """向会话所属 thread 的 Steer 队列投递运行时插话。"""
        text = payload.message.strip()
        if not text:
            raise HTTPException(
                status_code=422,
                detail={"detail": "steer message must not be empty", "code": "invalid_request"},
            )
        session = app.state.session_registry.get(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="session not found")

        from engram.backend.agents.middlewares.steer_queue import get_steer_queues

        get_steer_queues().put(session.thread_id, text)
        exec_registry: RunExecutionRegistry = app.state.execution_registry
        active = exec_registry.get_active_for_session(session_id)
        return {
            "queued": True,
            "session_id": session_id,
            "thread_id": session.thread_id,
            "run_id": active.run_id if active is not None else None,
        }

    @app.post("/sessions/{session_id}/report")
    async def generate_session_report(
        session_id: str,
        payload: ReportRequest | None = None,
    ) -> dict[str, Any]:
        """基于会话持久化 thread 状态按需合成报告。"""
        runtime = getattr(app.state, "runtime", None)
        if runtime is None:
            raise HTTPException(status_code=503, detail="agent runtime not ready")
        session = app.state.session_registry.get(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="session not found")

        topic = payload.topic.strip() if payload and payload.topic else None
        tid = str(session.thread_id or "").strip()
        if not tid or ".." in tid or "/" in tid or "\\" in tid:
            raise HTTPException(
                status_code=400,
                detail={"detail": "invalid session thread_id", "code": "invalid_request"},
            )
        cfg = getattr(runtime, "config", None)
        rc = getattr(cfg, "runtime", None) if cfg is not None else None
        logs_root = getattr(rc, "logs_root", None) if rc is not None else None
        threads_root = (
            (Path(str(logs_root)) / "threads").resolve()
            if logs_root
            else (Path(".engram") / "threads").resolve()
        )
        thread_dir = (threads_root / tid).resolve()
        if not thread_dir.is_relative_to(threads_root):
            raise HTTPException(
                status_code=400,
                detail={"detail": "session thread_id escapes threads root", "code": "invalid_request"},
            )

        from engram.backend.agents.reporting import agenerate_report_from_thread

        try:
            artifact = await agenerate_report_from_thread(
                runtime,
                topic=topic,
                thread_id=session.thread_id,
                thread_dir=thread_dir,
            )
        except Exception as exc:
            logger.exception("generate_session_report failed for session %s", session_id)
            raise HTTPException(
                status_code=503,
                detail={
                    "detail": f"report generation failed: {type(exc).__name__}",
                    "code": "service_unavailable",
                },
            ) from exc

        return {
            "session_id": session_id,
            "thread_id": session.thread_id,
            "final_report": artifact.final_report,
            "artifact_path": artifact.artifact_path,
            "title": artifact.title,
            "summary_bullets": artifact.summary_bullets,
            "sections": artifact.sections,
            "char_count": artifact.char_count,
            "source_count": artifact.source_count,
        }

    @app.get("/runs/{run_id}/stream")
    async def stream_run(
        run_id: str,
        after_seq: int | None = Query(default=None, ge=0),
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    ):
        exec_registry: RunExecutionRegistry = app.state.execution_registry
        active = exec_registry.get_run(run_id)
        effective_after = (
            after_seq
            if after_seq is not None
            else parse_last_event_id(last_event_id, expected_run_id=run_id)
        )

        if active is not None:
            return StreamingResponse(
                active.buffer.subscribe(after_seq=effective_after),
                media_type="text/event-stream",
                headers={
                    "X-Run-Id": run_id,
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                },
            )

        # 不在内存缓冲（如网关重启或已完成超 TTL）：查询持久层确认是否存在
        store = getattr(app.state, "run_store", None)
        record = store.get_run(run_id) if store is not None else None
        if record is None:
            raise HTTPException(status_code=404, detail="run not found")

        async def _truncated_once():
            yield format_control_sse(
                "buffer_truncated",
                {
                    "run_id": run_id,
                    "requested_after_seq": effective_after,
                    "min_available_seq": None,
                    "status": record.get("status"),
                    "action": "reload_from_snapshot",
                },
            )

        return StreamingResponse(
            _truncated_once(),
            media_type="text/event-stream",
            headers={"X-Run-Id": run_id, "Cache-Control": "no-cache"},
        )

    @app.get("/sessions/{session_id}/messages")
    async def list_session_messages(session_id: str) -> list[dict[str, Any]]:
        if getattr(app.state, "runtime", None) is None:
            raise HTTPException(status_code=503, detail="agent runtime not ready")
        session = app.state.session_registry.get(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="session not found")
        messages = await _load_thread_messages(app, session.thread_id)
        return [message_view_from(m).model_dump() for m in messages if is_ui_visible_message(m)]

    @app.get("/runs/{run_id}/report")
    def read_run_report(
        run_id: str,
        format: str = Query(default="markdown"),
    ):
        report_path = _find_report_path(app, run_id)
        if report_path is None:
            raise HTTPException(status_code=404, detail="run report not found")
        try:
            content = report_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise HTTPException(status_code=503, detail="run report unreadable") from exc
        if format == "json":
            return {
                "run_id": run_id,
                "report": content,
                "report_path": str(report_path),
            }
        return PlainTextResponse(
            content=content,
            media_type="text/markdown; charset=utf-8",
            headers={"X-Report-Path": str(report_path)},
        )

    @app.post("/internal/shutdown")
    async def internal_shutdown(request: Request) -> dict[str, Any]:
        """受鉴权保护的优雅停机端点（由 GatewaySupervisor 在租约归零时调用）。"""
        callback = getattr(app.state, "shutdown_callback", None)
        if callable(callback):
            loop = asyncio.get_running_loop()
            loop.call_later(0.05, callback)
            return {"shutting_down": True, "instance_id": getattr(app.state, "instance_id", None)}
        return {"shutting_down": False, "reason": "no_shutdown_hook"}
