"""SandboxBinder Protocol & PerSubagentBinder — 共享 thread sandbox 绑定契约与实现。

设计（proposal.md + design.md §2 shared thread sandbox）:
- shared thread sandbox：lead + self-copy + specialist 同一 sandbox_id（INV#3）
- 模式 B MCP：specialist 通过 SpecialistMcpServer 调 Engram 8 接口（INV#9）
- SandboxBinder 负责 specialist 与 sandbox 的绑定（per-specialist-call）
- PerSubagentBinder：线程安全绑定/释放，校验并复用父 thread sandbox_id，绝不新建沙箱
"""
from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Protocol

from engram.backend.agents.sandbox.integration.context import (
    get_sandbox_id,
    set_sandbox_id,
)


@dataclass(frozen=True)
class BoundSandbox:
    """specialist 沙箱绑定结果（shared thread sandbox，INV#3）。

    sandbox_id 与 lead agent 同一 thread sandbox_id（共享，非物理隔离）。
    specialist_name 标识哪个 specialist 绑定（per-specialist-call 生命周期）。
    """

    sandbox_id: str
    specialist_name: str


class SandboxBinder(Protocol):
    """沙箱绑定契约（specialist 调用前绑定 shared thread sandbox）。

    实现示例：PerSubagentBinder——复用 lead agent thread sandbox_id，
    不创建新 sandbox（shared thread sandbox，INV#3）。
    """

    def bind(self, specialist_name: str, sandbox_id: str) -> BoundSandbox:
        """绑定 specialist 与 sandbox，返 BoundSandbox。

        shared thread sandbox：复用传入的 sandbox_id，不创建新 sandbox。
        """
        ...


class PerSubagentBinder:
    """线程安全的 shared thread sandbox 绑定器（Phase 3A 加固）。

    INVARIANT:
    - 严格复用传入的 thread sandbox_id，绝不调用 acquire 创建新沙箱（INV#3）
    - 如注入 sandbox_provider，bind 前校验 sandbox_id 存在性
    - 支持 unbind 与 bind_context，超时或异常时自动清理绑定并恢复 ContextVar
    """

    def __init__(self, sandbox_provider: Any | None = None) -> None:
        self._sandbox_provider = sandbox_provider
        self._lock = threading.Lock()
        self._active_bindings: list[BoundSandbox] = []

    def bind(self, specialist_name: str, sandbox_id: str) -> BoundSandbox:
        if not specialist_name or not specialist_name.strip():
            raise ValueError("specialist_name must be a non-empty string")
        if not sandbox_id or not sandbox_id.strip():
            raise ValueError("sandbox_id must be a non-empty string")
        if (
            self._sandbox_provider is not None
            and self._sandbox_provider.get(sandbox_id) is None
        ):
            raise ValueError(
                f"shared thread sandbox_id not found in provider: {sandbox_id}"
            )
        bound = BoundSandbox(sandbox_id=sandbox_id, specialist_name=specialist_name)
        with self._lock:
            self._active_bindings.append(bound)
        return bound

    def unbind(self, bound: BoundSandbox) -> None:
        """释放单次 per-specialist-call 绑定（幂等，异常/超时安全）。"""
        with self._lock:
            try:
                self._active_bindings.remove(bound)
            except ValueError:
                pass

    def active_bindings(self) -> tuple[BoundSandbox, ...]:
        """返回当前活跃绑定快照（用于一致性观测与泄漏检查）。"""
        with self._lock:
            return tuple(self._active_bindings)

    @contextmanager
    def bind_context(
        self, specialist_name: str, sandbox_id: str
    ) -> Iterator[BoundSandbox]:
        """绑定并设置当前上下文 sandbox_id，退出/异常/超时必恢复并解绑。"""
        bound = self.bind(specialist_name, sandbox_id)
        prev_sandbox_id = get_sandbox_id()
        set_sandbox_id(bound.sandbox_id)
        try:
            yield bound
        finally:
            set_sandbox_id(prev_sandbox_id)
            self.unbind(bound)
