"""默认 MemoryProvider 主入口（组合 store + retriever + manager）。

承接 `Hezao-MemDesign-Docs/engram/48-memory-l1-base-layer.md` §4 Step 6.3 骨架
+ `49-memory-l2-default-strategies.md` §4 Step 5。

Layer 1：空骨架，build_default_provider() 返 NotImplementedError 占位。
Layer 2：部分组装 — 接收 store + retriever 参数注入，组装 manager + decay + forget。
Layer 3（本实现）：完整版 — 从 config 实例化 MarkdownFileStore + HybridRetriever，组装 DefaultMemoryProvider。

INVARIANT：
- DefaultMemoryProvider frozen dataclass，三组件构造时注入，运行时不可变
- shutdown duck-type：委托 store/retriever（hasattr 检查）
- store/retriever/journal 由调用方注入（Layer 2 测试 mock，Layer 3 后真实实例）
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Callable

from engram.backend.agents.memory.config import get_memory_config
from engram.backend.agents.memory.memory_manager import MemoryManager
from engram.backend.agents.memory.memory_provider import MemoryProvider
from engram.backend.agents.memory.memory_store import MemoryStore
from engram.backend.agents.memory.retriever import Retriever
from engram.backend.agents.memory.strategies.default.decay import EbbinghausDecayPolicy
from engram.backend.agents.memory.strategies.default.forget import CompositeForgetPolicy
from engram.backend.agents.memory.strategies.default.manager import DefaultMemoryManager
from engram.backend.agents.memory.strategies.default.retriever import HybridRetriever
from engram.backend.agents.memory.strategies.default.store import MarkdownFileStore


logger = logging.getLogger(__name__)


def _resolve_connect_timeout() -> float:
    raw = os.environ.get("ENGRAM_MEMORY_CONNECT_TIMEOUT", "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return 3.0


@dataclass(frozen=True)
class DefaultMemoryProvider:
    """默认 MemoryProvider 实现（组合 store + retriever + manager）。

    frozen dataclass，三组件构造时注入，运行时不可变。
    Lifecycle：构造即就绪，shutdown 走 hasattr duck-type（委托给 store/retriever）。
    """

    _store: MemoryStore
    _retriever: Retriever
    _manager: MemoryManager
    _degradation_warnings: tuple[str, ...] = ()

    @property
    def degradation_warnings(self) -> tuple[str, ...]:
        return self._degradation_warnings

    def store(self) -> MemoryStore:
        return self._store

    def retriever(self) -> Retriever:
        return self._retriever

    def manager(self) -> MemoryManager:
        return self._manager

    def shutdown(self) -> None:
        """可选 shutdown：委托给 store / retriever（若有）。

        hasattr duck-type：MarkdownFileStore 无 shutdown（纯文件），SQLiteShadowStore 有。
        """
        if hasattr(self._store, "shutdown"):
            self._store.shutdown()
        if hasattr(self._retriever, "shutdown"):
            self._retriever.shutdown()


def build_default_provider(
    *,
    store: MemoryStore | None = None,
    retriever: Retriever | None = None,
    decay_policy: EbbinghausDecayPolicy | None = None,
    forget_policy: CompositeForgetPolicy | None = None,
    journal: Callable[[str, dict], None] | None = None,
) -> MemoryProvider:
    """组装默认 MemoryProvider（Layer 3 完整版）。

    Args:
        store: 持久化后端（None 时从 config 实例化 MarkdownFileStore）
        retriever: 检索后端（None 时从 store + decay_policy 实例化 HybridRetriever）
        decay_policy: 衰减策略（None 时默认 EbbinghausDecayPolicy）
        forget_policy: 遗忘策略（None 时默认 CompositeForgetPolicy）
        journal: 事件回调（traceability B，None 时不发事件；Layer 4 注入 RunJournal）

    Returns:
        DefaultMemoryProvider（组合三组件）

    Layer 3：store/retriever 默认从 config 实例化（Layer 4 bootstrap 调此函数）。
    Layer 4 注入 journal（RunJournal）。
    """
    config = get_memory_config()
    decay = decay_policy or EbbinghausDecayPolicy()
    forget = forget_policy or CompositeForgetPolicy(decay)
    degradation_warnings: list[str] = []

    # 分层选配（issue 06/07 + runtime-hardening 不可达逐级降级）：
    # - redis + memory_pg 都配且均通 -> TieredMemoryStore
    # - 仅一端可达 -> 保留可用端并告警
    # - 均不可达或未配置 -> 回退 MarkdownFileStore
    if store is None:
        redis_url = config.redis_url
        pg_dsn = os.environ.get("ENGRAM_MEMORY_PG_DSN", "").strip()
        hot = None
        cold = None

        if redis_url:
            try:
                import redis

                from engram.backend.agents.memory.adapters.redis_store import RedisMemoryStore

                timeout = _resolve_connect_timeout()
                client = redis.Redis.from_url(
                    redis_url,
                    decode_responses=True,
                    socket_connect_timeout=timeout,
                    socket_timeout=timeout,
                )
                client.ping()
                hot = RedisMemoryStore(client, ttl_seconds=config.ttl_seconds)
            except Exception as exc:
                msg = (
                    f"Redis memory backend unreachable ({type(exc).__name__}: {exc}); "
                    "degrading hot tier"
                )
                logger.warning(msg)
                degradation_warnings.append(msg)

        if pg_dsn:
            try:
                from engram.backend.agents.memory.adapters.pg_store import PostgresMemoryStore

                cold = PostgresMemoryStore(pg_dsn)
            except Exception as exc:
                msg = (
                    f"Postgres memory backend unreachable ({type(exc).__name__}: {exc}); "
                    "degrading cold tier"
                )
                logger.warning(msg)
                degradation_warnings.append(msg)

        if hot is not None and cold is not None:
            from engram.backend.agents.memory.adapters.tiered_store import TieredMemoryStore

            store = TieredMemoryStore(hot, cold)
        elif hot is not None:
            store = hot
        elif cold is not None:
            store = cold
        else:
            if redis_url or pg_dsn:
                fallback_msg = (
                    f"External memory backends unavailable; falling back to MarkdownFileStore ({config.storage_path})"
                )
                logger.warning(fallback_msg)
                degradation_warnings.append(fallback_msg)
            store = MarkdownFileStore(config.storage_path)

    if retriever is None:
        try:
            retriever = HybridRetriever(store, decay)
        except Exception as exc:
            if isinstance(store, MarkdownFileStore):
                raise
            msg = (
                f"Memory retriever index build failed on {type(store).__name__} "
                f"({type(exc).__name__}: {exc}); falling back to MarkdownFileStore ({config.storage_path})"
            )
            logger.warning(msg)
            degradation_warnings.append(msg)
            if hasattr(store, "close"):
                try:
                    store.close()
                except Exception:
                    pass
            store = MarkdownFileStore(config.storage_path)
            retriever = HybridRetriever(store, decay)

    if journal is not None and degradation_warnings:
        try:
            journal("memory.degraded", {"warnings": list(degradation_warnings)})
        except Exception:
            pass

    manager = DefaultMemoryManager(
        store=store,
        decay_policy=decay,
        forget_policy=forget,
        journal=journal,  # traceability B 透传
    )
    return DefaultMemoryProvider(
        _store=store,
        _retriever=retriever,
        _manager=manager,
        _degradation_warnings=tuple(degradation_warnings),
    )
