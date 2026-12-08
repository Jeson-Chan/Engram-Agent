"""SSE 单调事件缓冲、Last-Event-ID 断线重放与 per-run 终态原子锁（Phase 1）。

设计契约（openspec/changes/gateway-runtime-poc/design.md Decision 2）：
- 每个 run 分配严格单调递增整数 `seq`（从 1 开始），SSE 帧格式：
    id: <run_id>:<seq>
    event: <event_type>
    data: {"seq": <seq>, "run_id": "<run_id>", "type": "<event_type>", ...}
- 客户端可通过 `Last-Event-ID: <run_id>:<seq>` 或 `?after_seq=<seq>` 续传：
  - 若 `after_seq >= min_available_seq - 1`：顺序补发 `seq > after_seq` 并无缝衔接实时流；
  - 若请求断点早于缓冲区已淘汰头部：首帧发送 `event: buffer_truncated`（含
    `min_available_seq` 与 `action: "reload_from_snapshot"`）后从当前可读边界继续。
- 并发控制与幂等：
  - 同一 session 已有活跃 run 且 `idempotency_key` 匹配 → 附着同一 run 重放/订阅；
  - 同一 session 已有活跃 run 且无/不匹配 `idempotency_key` → 抛出 `RunAlreadyActiveError` (409)。
- 取消与完成竞争：
  - 每个 run 持有独立 `asyncio.Lock` 与不可逆终态状态机（`pending -> running -> {success | error | cancelled}`），
    先入终态者胜出并原子写入 `RunStore` 与 `RunJournal`，后到分支跳过覆写。
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections import deque
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

DEFAULT_MAX_BUFFER_EVENTS = 2000
DEFAULT_COMPLETED_TTL_SECONDS = 300.0
DEFAULT_SSE_HEARTBEAT_SECONDS = 15.0


class RunAlreadyActiveError(RuntimeError):
    """同一会话已有活跃 run 且未命中 idempotency_key 时抛出（对应 HTTP 409）。"""

    def __init__(self, session_id: str, active_run_id: str) -> None:
        super().__init__(f"session {session_id} already has active run {active_run_id}")
        self.session_id = session_id
        self.active_run_id = active_run_id


def parse_last_event_id(
    last_event_id: str | None,
    *,
    expected_run_id: str | None = None,
) -> int:
    """解析 Last-Event-ID（支持 `<run_id>:<seq>` 或纯整数 `<seq>`）。"""
    if not last_event_id:
        return 0
    raw = last_event_id.strip()
    if not raw:
        return 0
    if ":" in raw:
        prefix, _, seq_part = raw.rpartition(":")
        if expected_run_id and prefix != expected_run_id:
            return 0
        raw = seq_part
    try:
        val = int(raw)
        return max(0, val)
    except ValueError:
        return 0


@dataclass(frozen=True)
class BufferedEvent:
    seq: int
    run_id: str
    event_type: str
    payload: dict[str, Any]

    def format_sse(self) -> str:
        body = dict(self.payload)
        body["seq"] = self.seq
        body["run_id"] = self.run_id
        body["type"] = self.event_type
        encoded = json.dumps(body, ensure_ascii=False)
        return f"id: {self.run_id}:{self.seq}\nevent: {self.event_type}\ndata: {encoded}\n\n"


def format_control_sse(event_type: str, payload: dict[str, Any]) -> str:
    """格式化不占用单调序列号的控制帧（如 buffer_truncated）。"""
    body = dict(payload)
    body["type"] = event_type
    encoded = json.dumps(body, ensure_ascii=False)
    return f"event: {event_type}\ndata: {encoded}\n\n"


class RunStreamBuffer:
    """单 run 内存事件环形缓冲 + 多订阅者实时广播。"""

    def __init__(
        self,
        run_id: str,
        *,
        max_events: int = DEFAULT_MAX_BUFFER_EVENTS,
    ) -> None:
        self.run_id = run_id
        self.max_events = max(1, int(max_events))
        self._events: deque[BufferedEvent] = deque()
        self._next_seq: int = 1
        self._evicted_count: int = 0
        self._closed: bool = False
        self._finished_monotonic: float | None = None
        self._notify_event = asyncio.Event()

    @property
    def latest_seq(self) -> int:
        return self._next_seq - 1

    @property
    def min_available_seq(self) -> int:
        if not self._events:
            return self._next_seq
        return self._events[0].seq

    @property
    def truncated(self) -> bool:
        return self._evicted_count > 0

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def finished_monotonic(self) -> float | None:
        return self._finished_monotonic

    def append(self, event_type: str, payload: dict[str, Any] | None = None) -> BufferedEvent:
        """分配单调 seq 并写入缓冲，唤醒所有等待中的订阅者。"""
        ev = BufferedEvent(
            seq=self._next_seq,
            run_id=self.run_id,
            event_type=event_type,
            payload=dict(payload or {}),
        )
        self._next_seq += 1
        if len(self._events) >= self.max_events:
            self._events.popleft()
            self._evicted_count += 1
        self._events.append(ev)
        self._wake_waiters()
        return ev

    def close(self) -> None:
        """标记流已到达终态，唤醒所有订阅者收尾退出。"""
        if not self._closed:
            self._closed = True
            self._finished_monotonic = time.monotonic()
            self._wake_waiters()

    def _wake_waiters(self) -> None:
        ev = self._notify_event
        self._notify_event = asyncio.Event()
        ev.set()

    async def subscribe(
        self,
        *,
        after_seq: int = 0,
        heartbeat_interval: float = DEFAULT_SSE_HEARTBEAT_SECONDS,
    ) -> AsyncIterator[str]:
        """从 `after_seq` 之后按序重放缓冲事件，并衔接实时流直到终态。"""
        cursor = max(0, int(after_seq))

        # 若客户端断点早于缓冲区已被裁剪的头部，先发送 buffer_truncated 降级信号
        if self._evicted_count > 0 and cursor < self.min_available_seq - 1:
            yield format_control_sse(
                "buffer_truncated",
                {
                    "run_id": self.run_id,
                    "requested_after_seq": cursor,
                    "min_available_seq": self.min_available_seq,
                    "action": "reload_from_snapshot",
                },
            )
            cursor = self.min_available_seq - 1

        while True:
            # 先捕获当前通知事件，再检查缓冲区：
            # - 若 batch 非空，yield 完后立即 continue 重新检查（避免 yield 暂停期间
            #   生产者 append/close 替换 _notify_event 导致丢唤醒）；
            # - 若 batch 为空且未 closed，在检查之后发生的任何 append/close 都会触发
            #   已捕获的 waiter，确保绝不挂死。
            waiter = self._notify_event
            batch = [ev for ev in self._events if ev.seq > cursor]
            if batch:
                for ev in batch:
                    cursor = ev.seq
                    yield ev.format_sse()
                continue

            if self._closed:
                break

            if heartbeat_interval is not None and heartbeat_interval > 0:
                try:
                    await asyncio.wait_for(waiter.wait(), timeout=heartbeat_interval)
                except asyncio.TimeoutError:
                    if not self._closed:
                        yield ": keepalive\n\n"
            else:
                await waiter.wait()


@dataclass
class ActiveRun:
    run_id: str
    session_id: str
    thread_id: str
    buffer: RunStreamBuffer
    idempotency_key: str | None = None
    terminal_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    terminal_status: str | None = None
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    thread_cancel_event: threading.Event = field(default_factory=threading.Event)
    task: asyncio.Task[Any] | None = None
    final_report: str = ""
    report_path: str | None = None
    events_path: str | None = None

    @property
    def is_active(self) -> bool:
        return self.terminal_status is None


class RunExecutionRegistry:
    """管理网关内活跃 run 与完成态短时缓冲（供重连 / 取消 / 幂等附着）。"""

    def __init__(
        self,
        *,
        max_buffer_events: int = DEFAULT_MAX_BUFFER_EVENTS,
        completed_ttl_seconds: float = DEFAULT_COMPLETED_TTL_SECONDS,
    ) -> None:
        self.max_buffer_events = max_buffer_events
        self.completed_ttl_seconds = completed_ttl_seconds
        self._active_by_session: dict[str, ActiveRun] = {}
        self._runs_by_id: dict[str, ActiveRun] = {}

    def _evict_expired(self) -> None:
        now = time.monotonic()
        expired = [
            rid
            for rid, run in self._runs_by_id.items()
            if not run.is_active
            and run.buffer.finished_monotonic is not None
            and (now - run.buffer.finished_monotonic) > self.completed_ttl_seconds
        ]
        for rid in expired:
            self._runs_by_id.pop(rid, None)

    def get_active_for_session(self, session_id: str) -> ActiveRun | None:
        run = self._active_by_session.get(session_id)
        if run is not None and not run.is_active:
            self._active_by_session.pop(session_id, None)
            return None
        return run

    def get_run(self, run_id: str) -> ActiveRun | None:
        self._evict_expired()
        return self._runs_by_id.get(run_id)

    def check_or_attach(
        self,
        session_id: str,
        *,
        idempotency_key: str | None = None,
    ) -> ActiveRun | None:
        """检查 session 活跃冲突：
        - 无活跃 run → 返回 None（调用方可新建）
        - 有活跃 run 且 idempotency_key 匹配 → 返回该 ActiveRun（附着续流）
        - 有活跃 run 且无/不匹配 idempotency_key → 抛 RunAlreadyActiveError (409)
        """
        self._evict_expired()
        existing = self.get_active_for_session(session_id)
        if existing is None:
            return None
        if idempotency_key and existing.idempotency_key == idempotency_key:
            return existing
        raise RunAlreadyActiveError(session_id=session_id, active_run_id=existing.run_id)

    def register(
        self,
        *,
        run_id: str,
        session_id: str,
        thread_id: str,
        idempotency_key: str | None = None,
        events_path: str | None = None,
    ) -> ActiveRun:
        self._evict_expired()
        active = ActiveRun(
            run_id=run_id,
            session_id=session_id,
            thread_id=thread_id,
            buffer=RunStreamBuffer(run_id, max_events=self.max_buffer_events),
            idempotency_key=idempotency_key,
            events_path=events_path,
        )
        self._active_by_session[session_id] = active
        self._runs_by_id[run_id] = active
        return active

    async def finalize(
        self,
        active: ActiveRun,
        *,
        status: str,
        on_commit: Callable[[], None] | None = None,
        terminal_event_type: str | None = None,
        terminal_payload: dict[str, Any] | None = None,
    ) -> bool:
        """原子提交不可逆终态（先入终态者胜出）。

        返回 True 表示本次调用成功提交终态；返回 False 表示已由并发分支提交终态。
        """
        async with active.terminal_lock:
            if active.terminal_status is not None:
                return False
            active.terminal_status = status
            if self._active_by_session.get(active.session_id) is active:
                self._active_by_session.pop(active.session_id, None)
            if on_commit is not None:
                on_commit()
            if terminal_event_type:
                active.buffer.append(terminal_event_type, terminal_payload or {})
            active.buffer.close()
            return True
