"""SubagentRuntime — 进程内调用 lead factory 实现（Engram self-copy subagent）。

设计（spec.md SubagentProvider/SubagentRuntime Requirement + design.md §2 + Phase 3A）:
- sync only MVP（INV#5）
- 复用 lead agent factory（create_engram_agent），参数化 toolsets（leaf role）
- leaf role 递归硬门禁：max_spawn_depth=1，通过 ContextVar 跨线程传播阻断嵌套 spawn（INV#4）
- isolated context：全新 ThreadState，不继承父 message history
- shared thread sandbox：经 SandboxBinder 绑定复用父 sandbox_id，退出/超时必解绑（INV#3）
- 超时收敛：通过独立 worker 线程 + timeout 强制收敛并抛 SubagentTimeoutError
- max_steps 限制：超限抛 SubagentMaxStepsError
- 凭据脱敏：输出与异常统一经过 redact_secrets，零明文凭据泄漏
- 同时实现 SpecialistRuntime.invoke 与 SubagentProvider.spawn
"""
from __future__ import annotations

import contextvars
import ctypes
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler

from engram.backend.agents.multiagent.exceptions import (
    SpecialistCrashError,
    SpecialistError,
    SpecialistStartupError,
    SubagentCancelledError,
    SubagentError,
    SubagentMaxStepsError,
    SubagentSpawnDepthError,
    SubagentTimeoutError,
)
from engram.backend.agents.multiagent.redaction import redact_secrets
from engram.backend.agents.multiagent.sandbox_binder import (
    BoundSandbox,
    PerSubagentBinder,
    SandboxBinder,
)
from engram.backend.agents.multiagent.types import (
    SpecialistRawResult,
    SpecialistRequest,
    SubagentRequest,
    SubagentResult,
)
from engram.backend.agents.sandbox.integration.context import (
    get_sandbox_id,
    set_sandbox_id,
)

# LangChain 1.x 把每个 middleware hook 编译成独立 graph 节点：一轮 ReAct
# （before_agent/before_model/after_model/after_agent 全链 + model）实测 ≈20 个
# 节点。recursion_limit 是「节点数」不是「步数」，×2 连一轮都跑不完；
# 用 25 留余量，让 max_steps=10 真的对应 ~10 轮模型调用。
_NODES_PER_STEP = 25

# Phase 3A 硬门禁：leaf-only，最大派生深度锁定为 1
MAX_SPAWN_DEPTH = 1
_DEFAULT_CANCEL_GRACE_SECONDS = 0.5

_spawn_depth: contextvars.ContextVar[int] = contextvars.ContextVar(
    "multiagent_spawn_depth", default=0
)
_cancel_event_var: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar(
    "multiagent_cancel_event", default=None
)
_parent_cancel_var: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar(
    "engram_subagent_parent_cancel", default=None
)
_progress_emitter_var: contextvars.ContextVar[Callable[[dict[str, Any]], None] | None] = (
    contextvars.ContextVar("engram_subagent_progress_emitter", default=None)
)


@contextmanager
def subagent_execution_context(
    *,
    cancel_event: threading.Event | None = None,
    emit_progress: Callable[[dict[str, Any]], None] | None = None,
) -> Iterator[None]:
    """Set parent cancellation event and progress emitter ContextVars for subagent runs."""
    cancel_token = _parent_cancel_var.set(cancel_event)
    emitter_token = _progress_emitter_var.set(emit_progress)
    try:
        yield
    finally:
        _progress_emitter_var.reset(emitter_token)
        _parent_cancel_var.reset(cancel_token)


def get_spawn_depth() -> int:
    """获取当前执行上下文的 subagent 派生深度（lead=0，leaf subagent=1）。"""
    return _spawn_depth.get()


def get_cancel_event() -> threading.Event | None:
    """获取当前子代理调用的协作取消事件（非子代理上下文返回 None）。"""
    return _cancel_event_var.get()


def is_subagent_cancelled() -> bool:
    """检查当前子代理是否已超时/被取消。"""
    ev = _cancel_event_var.get()
    return ev is not None and ev.is_set()


def check_subagent_cancelled() -> None:
    """若当前子代理已被取消，立即抛 SubagentTimeoutError 阻断后续副作用。"""
    if is_subagent_cancelled():
        raise SubagentTimeoutError(
            "subagent execution aborted after timeout cancellation",
            details={"cancelled": True},
        )


def _interrupt_worker_thread(
    thread_id: int | None,
    exc_type: type[BaseException] = SubagentTimeoutError,
) -> bool:
    """向运行中的子代理工作线程注入异步取消/超时异常，促使线程尽快终止。"""
    if thread_id is None:
        return False
    try:
        res = ctypes.pythonapi.PyThreadState_SetAsyncExc(
            ctypes.c_ulong(thread_id),
            ctypes.py_object(exc_type),
        )
        if res > 1:
            ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(thread_id), None)
            return False
        return res == 1
    except Exception:
        return False


class _CancellationCallbackHandler(BaseCallbackHandler):
    """LangChain/LangGraph 协作取消与进度回调：一旦取消事件置位立即中止下一步调用，并按步发送进度事件。"""

    def __init__(
        self,
        cancel_event: threading.Event,
        *,
        parent_cancel: threading.Event | None = None,
        subagent_id: str = "",
        goal: str = "",
        start_time: float | None = None,
        emit: Callable[[dict[str, Any]], None] | None = None,
        step_counter: list[int] | None = None,
    ) -> None:
        super().__init__()
        self._cancel_event = cancel_event
        self._parent_cancel = parent_cancel
        self._subagent_id = subagent_id
        self._goal = goal
        self._start_time = start_time if start_time is not None else time.time()
        self._emit = emit
        self._step_counter = step_counter if step_counter is not None else [0]
        self._step_lock = threading.Lock()

    def _check(self) -> None:
        if self._parent_cancel is not None and self._parent_cancel.is_set():
            self._cancel_event.set()
            raise SubagentCancelledError("subagent cancelled by parent run")
        if self._cancel_event.is_set():
            raise SubagentTimeoutError(
                "subagent execution aborted after timeout cancellation",
                details={"cancelled": True},
            )

    def _emit_progress(self, tool_name: str) -> None:
        with self._step_lock:
            self._step_counter[0] += 1
            step = self._step_counter[0]
        if self._emit is not None:
            self._emit({
                "type": "subagent_progress",
                "subagent_id": self._subagent_id,
                "goal": self._goal,
                "status": "running",
                "step": step,
                "tool_name": tool_name,
                "duration_seconds": round(time.time() - self._start_time, 3),
            })

    def on_llm_start(self, *args: Any, **kwargs: Any) -> None:
        self._check()

    def on_chat_model_start(self, *args: Any, **kwargs: Any) -> None:
        self._check()
        self._emit_progress("thinking")

    def on_tool_start(
        self, serialized: dict[str, Any] | None = None, *args: Any, **kwargs: Any
    ) -> None:
        self._check()
        tool_name = (
            (serialized or {}).get("name")
            or kwargs.get("name")
            or "tool"
        )
        self._emit_progress(str(tool_name))

    def on_chain_start(self, *args: Any, **kwargs: Any) -> None:
        self._check()


class SubagentRuntime:
    """进程内调用 lead factory runtime（Engram self-copy subagent）。

    sync only MVP（INV#5）。leaf role（INV#4，max_spawn_depth=1）+ isolated context
    + shared thread sandbox（SandboxBinder）+ 超时收敛 + 凭据脱敏。
    """

    def __init__(
        self,
        agent_factory: Callable[[], Any] | None = None,
        *,
        max_spawn_depth: int = MAX_SPAWN_DEPTH,
        sandbox_binder: SandboxBinder | None = None,
        cancel_grace_seconds: float = _DEFAULT_CANCEL_GRACE_SECONDS,
        max_concurrent: int = 3,
    ) -> None:
        """agent_factory: callable returning a runnable lead agent (leaf role, no multiagent tools).

        If None, _get_agent raises SpecialistStartupError (bootstrap injects factory).
        max_spawn_depth is hard-capped at MAX_SPAWN_DEPTH=1 (leaf-only).
        """
        if max_spawn_depth < 1 or max_spawn_depth > MAX_SPAWN_DEPTH:
            raise ValueError(
                f"max_spawn_depth must be between 1 and {MAX_SPAWN_DEPTH}, got {max_spawn_depth}"
            )
        self._agent_factory = agent_factory
        self._max_spawn_depth = max_spawn_depth
        self._sandbox_binder: SandboxBinder = sandbox_binder or PerSubagentBinder()
        self._cancel_grace_seconds = max(0.05, float(cancel_grace_seconds))
        self._max_concurrent = max(1, int(max_concurrent))
        self._concurrency_sem = threading.BoundedSemaphore(self._max_concurrent)

    @property
    def sandbox_binder(self) -> SandboxBinder:
        return self._sandbox_binder

    @property
    def max_spawn_depth(self) -> int:
        return self._max_spawn_depth

    def invoke(self, request: SpecialistRequest) -> SpecialistRawResult:
        current_depth = get_spawn_depth()
        if current_depth >= self._max_spawn_depth:
            raise SubagentSpawnDepthError(
                depth=current_depth + 1,
                max_depth=self._max_spawn_depth,
            )

        parent_cancel = _parent_cancel_var.get()
        emitter = _progress_emitter_var.get()
        subagent_id = f"sub-{uuid.uuid4().hex[:8]}"
        start = time.time()
        step_counter = [0]

        def _emit(payload: dict[str, Any]) -> None:
            if emitter is None:
                return
            try:
                emitter(payload)
            except Exception:
                pass

        agent = self._get_agent()

        while True:
            if parent_cancel is not None and parent_cancel.is_set():
                _emit({
                    "type": "subagent_end",
                    "subagent_id": subagent_id,
                    "goal": request.goal,
                    "status": "cancelled",
                    "step": 0,
                    "tool_name": "",
                    "duration_seconds": time.time() - start,
                    "content": "subagent cancelled before start",
                    "summary_preview": "subagent cancelled before start",
                })
                raise SubagentCancelledError("subagent cancelled before start")
            if self._concurrency_sem.acquire(timeout=0.1):
                break

        try:
            bound: BoundSandbox | None = None
            prev_sandbox_id = get_sandbox_id()
            unbind_lock = threading.Lock()
            unbound = False
            defer_unbind_to_worker = False

            def _release_binding_once() -> None:
                nonlocal unbound
                if bound is None:
                    return
                with unbind_lock:
                    if unbound:
                        return
                    unbound = True
                unbind = getattr(self._sandbox_binder, "unbind", None)
                if callable(unbind):
                    unbind(bound)

            depth_token = _spawn_depth.set(current_depth + 1)
            try:
                if request.sandbox_id:
                    bound = self._sandbox_binder.bind("subagent", request.sandbox_id)
                    set_sandbox_id(bound.sandbox_id)

                _emit({
                    "type": "subagent_start",
                    "subagent_id": subagent_id,
                    "goal": request.goal,
                    "status": "running",
                    "step": 0,
                    "tool_name": "",
                    "duration_seconds": 0.0,
                })

                state = self._create_isolated_state(
                    request,
                    bound_sandbox_id=bound.sandbox_id if bound is not None else request.sandbox_id,
                )
                invoke_config = {"recursion_limit": request.max_steps * _NODES_PER_STEP}
                result, worker_still_alive = self._run_with_timeout(
                    agent,
                    state,
                    invoke_config,
                    timeout_seconds=request.timeout_seconds,
                    max_steps=request.max_steps,
                    on_worker_exit=_release_binding_once,
                    parent_cancel=parent_cancel,
                    subagent_id=subagent_id,
                    goal=request.goal,
                    start_time=start,
                    emit=_emit,
                    step_counter=step_counter,
                )
                defer_unbind_to_worker = worker_still_alive
                raw_output = redact_secrets(self._extract_output(result))
                duration = time.time() - start
                _emit({
                    "type": "subagent_end",
                    "subagent_id": subagent_id,
                    "goal": request.goal,
                    "status": "completed",
                    "step": step_counter[0],
                    "tool_name": "",
                    "duration_seconds": duration,
                    "content": raw_output,
                    "summary_preview": raw_output[:240],
                })
                return SpecialistRawResult(
                    raw_output=raw_output,
                    duration_seconds=duration,
                )
            except (SubagentTimeoutError, SubagentCancelledError) as exc:
                # 若工作线程仍滞留在不可中断阻塞调用中，不得提前解绑 sandbox，由工作线程退出时自动解绑
                defer_unbind_to_worker = not bool(exc.details.get("stopped", True))
                status = "cancelled" if isinstance(exc, SubagentCancelledError) else "failed"
                err_msg = redact_secrets(str(exc))
                _emit({
                    "type": "subagent_end",
                    "subagent_id": subagent_id,
                    "goal": request.goal,
                    "status": status,
                    "step": step_counter[0],
                    "tool_name": "",
                    "duration_seconds": time.time() - start,
                    "content": err_msg,
                    "summary_preview": err_msg[:240],
                })
                raise
            except BaseException as exc:
                err_msg = redact_secrets(str(exc))
                _emit({
                    "type": "subagent_end",
                    "subagent_id": subagent_id,
                    "goal": request.goal,
                    "status": "failed",
                    "step": step_counter[0],
                    "tool_name": "",
                    "duration_seconds": time.time() - start,
                    "content": err_msg,
                    "summary_preview": err_msg[:240],
                })
                raise
            finally:
                _spawn_depth.reset(depth_token)
                if bound is not None:
                    set_sandbox_id(prev_sandbox_id)
                    if not defer_unbind_to_worker:
                        _release_binding_once()
        finally:
            self._concurrency_sem.release()

    def spawn(self, request: SubagentRequest) -> SubagentResult:
        """SubagentProvider Protocol 入口：带 max_spawn_depth=1、超时收敛与凭据脱敏。"""
        spec_req = SpecialistRequest(
            goal=request.goal,
            success_criteria=request.success_criteria,
            context_summary=request.context_summary,
            sandbox_id=request.sandbox_id,
            artifacts_path=request.artifacts_path,
            max_steps=request.max_steps,
            timeout_seconds=request.timeout_seconds,
            allowed_tools=request.allowed_tools,
            skill_injection=request.skill_injection,
        )
        try:
            raw = self.invoke(spec_req)
        except SubagentError:
            raise
        except SpecialistError as exc:
            raise SubagentError(str(exc), details=dict(exc.details)) from exc

        return SubagentResult(
            summary=raw.raw_output,
            artifacts=raw.artifacts,
            success=bool(raw.raw_output.strip()),
            usage=raw.usage,
            duration_seconds=raw.duration_seconds,
        )

    def _run_with_timeout(
        self,
        agent: Any,
        state: dict,
        invoke_config: dict[str, Any],
        *,
        timeout_seconds: float | None,
        max_steps: int,
        on_worker_exit: Callable[[], None] | None = None,
        parent_cancel: threading.Event | None = None,
        subagent_id: str = "",
        goal: str = "",
        start_time: float | None = None,
        emit: Callable[[dict[str, Any]], None] | None = None,
        step_counter: list[int] | None = None,
    ) -> tuple[Any, bool]:
        crash_msg: str | None = None
        try:
            cancel_event = threading.Event()
            cfg = dict(invoke_config)
            configurable = dict(cfg.get("configurable") or {})
            configurable["cancel_event"] = cancel_event
            cfg["configurable"] = configurable
            callbacks = list(cfg.get("callbacks") or [])
            callbacks.append(
                _CancellationCallbackHandler(
                    cancel_event,
                    parent_cancel=parent_cancel,
                    subagent_id=subagent_id,
                    goal=goal,
                    start_time=start_time,
                    emit=emit,
                    step_counter=step_counter,
                )
            )
            cfg["callbacks"] = callbacks

            if (timeout_seconds is not None and timeout_seconds > 0) or parent_cancel is not None:
                result_box: list[Any] = []
                error_box: list[BaseException] = []
                done = threading.Event()

                def _worker() -> None:
                    token = _cancel_event_var.set(cancel_event)
                    try:
                        result_box.append(agent.invoke(state, config=cfg))
                    except BaseException as exc:  # noqa: BLE001
                        error_box.append(exc)
                    finally:
                        _cancel_event_var.reset(token)
                        if on_worker_exit is not None:
                            try:
                                on_worker_exit()
                            except Exception:
                                pass
                        done.set()

                ctx = contextvars.copy_context()
                thread = threading.Thread(
                    target=ctx.run,
                    args=(_worker,),
                    name="engram-subagent",
                    daemon=True,
                )
                thread.start()

                deadline = (
                    time.monotonic() + timeout_seconds
                    if timeout_seconds is not None and timeout_seconds > 0
                    else None
                )
                while not done.is_set():
                    if parent_cancel is not None and parent_cancel.is_set():
                        cancel_event.set()
                        grace_deadline = time.monotonic() + self._cancel_grace_seconds
                        while thread.is_alive() and time.monotonic() < grace_deadline:
                            _interrupt_worker_thread(thread.ident, SubagentCancelledError)
                            rem = max(0.0, grace_deadline - time.monotonic())
                            thread.join(timeout=min(0.05, rem))
                        stopped = not thread.is_alive()
                        raise SubagentCancelledError(
                            "subagent cancelled by parent run",
                            details={"cancelled": True, "stopped": stopped},
                        )
                    if deadline is not None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        wait_timeout = min(0.1, remaining)
                    else:
                        wait_timeout = 0.1
                    done.wait(timeout=wait_timeout)

                if not done.is_set():
                    # 1) 协作取消：立即阻断任何后续 LangGraph step / 回调 / Sandbox 写入
                    cancel_event.set()
                    # 2) 在 grace 窗口内轮询注入异步中断并等待工作线程真正退出
                    grace_deadline = time.monotonic() + self._cancel_grace_seconds
                    while thread.is_alive() and time.monotonic() < grace_deadline:
                        _interrupt_worker_thread(thread.ident, SubagentTimeoutError)
                        rem = max(0.0, grace_deadline - time.monotonic())
                        thread.join(timeout=min(0.05, rem))
                    stopped = not thread.is_alive()
                    raise SubagentTimeoutError(
                        f"subagent timed out after {timeout_seconds}s",
                        details={
                            "timeout_seconds": timeout_seconds,
                            "cancelled": True,
                            "stopped": stopped,
                        },
                    )
                thread.join(timeout=self._cancel_grace_seconds)
                if error_box:
                    raise error_box[0]
                return (result_box[0] if result_box else None), thread.is_alive()
            return agent.invoke(state, config=cfg), False
        except RecursionError as exc:
            raise SubagentMaxStepsError(max_steps=max_steps) from exc
        except (SubagentError, SpecialistError):
            raise
        except Exception as e:
            crash_msg = redact_secrets(str(e))
        raise SpecialistCrashError(crash_msg)

    def _get_agent(self) -> Any:
        if self._agent_factory is not None:
            return self._agent_factory()
        raise SpecialistStartupError(
            "agent_factory not configured (bootstrap must inject leaf-role factory)"
        )

    def _create_isolated_state(
        self,
        request: SpecialistRequest,
        *,
        bound_sandbox_id: str | None = None,
    ) -> dict:
        """Create isolated ThreadState (goal + structured context_summary + success_criteria, no inherited messages).

        isolated context（INV#4）：全新 ThreadState，不继承父 messages/observations/sources。
        shared thread sandbox（INV#3）：复用父 sandbox_id。
        """
        from engram.backend.agents.state.thread_state import (
            create_initial_thread_state,
        )

        prompt_parts = [request.goal]
        if request.context_summary:
            prompt_parts.append(f"\n\n## Context Summary\n{request.context_summary}")
        if request.success_criteria:
            prompt_parts.append(f"\n\n## Success Criteria\n{request.success_criteria}")
        prompt_text = "".join(prompt_parts)

        state = create_initial_thread_state(prompt_text)
        if request.context_summary:
            state["metadata"]["context_summary"] = request.context_summary
        if request.success_criteria:
            state["metadata"]["success_criteria"] = request.success_criteria
        sandbox_id = bound_sandbox_id if bound_sandbox_id is not None else request.sandbox_id
        if sandbox_id:
            state["sandbox"] = {"sandbox_id": sandbox_id}
        return dict(state)

    def _extract_output(self, result: Any) -> str:
        """Extract output text from agent result (last message content)."""
        if isinstance(result, dict):
            messages = result.get("messages", [])
            if messages:
                last = messages[-1]
                content = getattr(last, "content", None)
                if content is not None:
                    return str(content)
                return str(last)
            return ""
        return str(result)
