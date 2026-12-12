from __future__ import annotations

import hashlib
import threading
from collections import OrderedDict
from pathlib import Path

from engram.backend.agents.sandbox.contracts import SandboxProvider
from engram.backend.agents.sandbox.guards.audit_guard import AuditGuard
from engram.backend.agents.sandbox.guards.local_security_guard import (
    LocalSecurityGuard,
)
from engram.backend.agents.sandbox.runtimes.local_runtime import LocalRuntime
from engram.backend.agents.sandbox.sandbox import Sandbox
from engram.backend.agents.sandbox.translators.local_path_translator import (
    LocalPathTranslator,
)
from engram.backend.agents.sandbox.types import PathMapping

_DEFAULT_LRU_SIZE = 256


def _deterministic_sandbox_id(user_id: str | None, thread_id: str | None) -> str:
    """确定性 sandbox_id = sha256(user:thread)[:8]。跨进程可推导。"""
    raw = f"{user_id or 'default'}:{thread_id or 'default'}"
    return hashlib.sha256(raw.encode()).hexdigest()[:8]


class LocalSandboxProvider(SandboxProvider):
    """LocalSandboxProvider — LRU 缓存 + 确定性 ID。

    INVARIANT:
    - acquire(thread_id) → per-thread sandbox，确定性 ID = sha256(user:thread)[:8]
    - thread_id 必传（Grill #6：去掉 legacy 单例，None 抛 ValueError）
    - LRU 缓存默认 256 条，超出按 LRU 驱逐（驱逐前调 sandbox.close()）
    - release no-op（保留缓存，下次复用）
    - get 纯内存查找，事件循环安全
    - 构造 Sandbox 时组合 LocalRuntime + LocalPathTranslator + LocalSecurityGuard
    - _sandboxes OrderedDict 全部读写路径用 _lock 保护（严重1 修复）
    - LRU 驱逐在锁内 pop 元组，锁外调 sandbox.close()（避免持锁阻塞 I/O）
    """

    uses_thread_data_mounts = True
    needs_upload_permission_adjustment = False

    def __init__(
        self,
        path_mappings: list[PathMapping] | None = None,
        lru_size: int = _DEFAULT_LRU_SIZE,
        sandbox_config=None,
        *,
        allow_host_bash: bool | None = None,
        command_timeout_seconds: float | None = None,
    ) -> None:
        self._path_mappings = path_mappings or []
        self._lru_size = lru_size
        self._sandboxes: OrderedDict[str, Sandbox] = OrderedDict()
        self._lock = threading.Lock()
        if allow_host_bash is not None:
            self._allow_host_bash = allow_host_bash
        elif sandbox_config is not None:
            self._allow_host_bash = getattr(sandbox_config, "allow_host_bash", True)
        else:
            self._allow_host_bash = True
        self._command_timeout_seconds = command_timeout_seconds
        if self._command_timeout_seconds is None and sandbox_config is not None:
            self._command_timeout_seconds = getattr(
                sandbox_config, "command_timeout_seconds", None
            )
        raw_profile = (
            getattr(sandbox_config, "local_profile", "dev")
            if sandbox_config is not None
            else "dev"
        )
        self._local_profile: str = "container" if raw_profile == "container" else "dev"
        self._allowed_commands: tuple[str, ...] = tuple(
            getattr(sandbox_config, "allowed_commands", ()) or ()
        )
        self._blocked_commands: tuple[str, ...] = tuple(
            getattr(sandbox_config, "blocked_commands", ()) or ()
        )

    def acquire(
        self, thread_id: str | None = None, *, user_id: str | None = None
    ) -> str:
        if thread_id is None:
            raise ValueError(
                "thread_id is required (legacy singletons removed, Grill #6)"
            )
        sandbox_id = _deterministic_sandbox_id(user_id, thread_id)

        evicted: Sandbox | None = None
        with self._lock:
            if sandbox_id in self._sandboxes:
                self._sandboxes.move_to_end(sandbox_id)
                return sandbox_id

            writable_root = next(
                (m.local_path for m in self._path_mappings if not m.read_only),
                None,
            )
            working_dir = writable_root or (
                self._path_mappings[0].local_path if self._path_mappings else None
            )
            for m in self._path_mappings:
                if not m.read_only:
                    Path(m.local_path).mkdir(parents=True, exist_ok=True)
            runtime = (
                LocalRuntime(
                    allow_host_bash=self._allow_host_bash,
                    timeout_seconds=self._command_timeout_seconds,
                    working_dir=working_dir,
                    path_mappings=self._path_mappings,
                )
                if self._command_timeout_seconds is not None
                else LocalRuntime(
                    allow_host_bash=self._allow_host_bash,
                    working_dir=working_dir,
                    path_mappings=self._path_mappings,
                )
            )
            translator = LocalPathTranslator(
                self._path_mappings,
                allow_host_paths=(self._local_profile == "dev"),
            )
            guard = AuditGuard(
                LocalSecurityGuard(
                    self._path_mappings,
                    profile=self._local_profile,
                    allowed_commands=self._allowed_commands,
                    blocked_commands=self._blocked_commands,
                )
            )
            sandbox = Sandbox(sandbox_id, runtime, translator, guard)
            self._sandboxes[sandbox_id] = sandbox

            if len(self._sandboxes) > self._lru_size:
                _evicted_id, evicted = self._sandboxes.popitem(last=False)

        # 锁外 close 避免持锁阻塞 I/O（被驱逐 sandbox 可能正被别线程用，
        # 但 close 是 LocalRuntime 的 no-op，不会炸）
        if evicted is not None:
            evicted.close()
        return sandbox_id

    def get(self, sandbox_id: str) -> Sandbox | None:
        with self._lock:
            return self._sandboxes.get(sandbox_id)

    def release(self, sandbox_id: str) -> None:
        pass

    def reset(self) -> None:
        with self._lock:
            self._sandboxes.clear()

    def shutdown(self) -> None:
        with self._lock:
            sandboxes = list(self._sandboxes.values())
            self._sandboxes.clear()
        # 锁外逐个 close，避免持锁时阻塞
        for sandbox in sandboxes:
            sandbox.close()
