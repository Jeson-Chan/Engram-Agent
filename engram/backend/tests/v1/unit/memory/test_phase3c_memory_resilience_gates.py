"""Phase 3C 阻断性门禁测试 — Memory 热冷层一致性、故障恢复、隔离与迁移回滚。

覆盖 OpenSpec `phase3c-memory-resilience` 全部验收门禁：
1. 热冷层硬删除防回流（Redis 故障 → 恢复 → 补偿驱逐，单条与分区双测，含真实 PG+Redis）
2. PG/Redis 可用/故障/恢复读写矩阵（热层写入容错、冷层不可达显式抛错、恢复回暖与防陈旧热读）
3. 多租户 `(user_id, thread_id)` 零越权隔离（存储、过滤、召回与分区清除）
4. `traces.md <-> PG` 迁移 `.bak` 备份、`--verify` 集合校验与 `--rollback-export` 无损导出
5. Redis Stream 崩溃重启 `reclaim_pending` 恢复 + 超重试毒丸失败审计并 ACK（fakeredis + 真实 Redis）
6. 进程内 `MemoryWorker` 优雅 `shutdown()` 全量排空与崩溃丢失窗口显式日志契约
"""

from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import fakeredis
import pytest
from langchain_core.messages import AIMessage, HumanMessage

from engram.backend.agents.memory.adapters.migration import (
    backup_markdown_traces,
    export_pg_to_markdown,
    migrate_markdown_to_pg,
    verify_migration,
)
from engram.backend.agents.memory.adapters.migration import (
    main as migration_cli_main,
)
from engram.backend.agents.memory.adapters.pg_store import PostgresMemoryStore
from engram.backend.agents.memory.adapters.redis_store import RedisMemoryStore
from engram.backend.agents.memory.adapters.tiered_store import TieredMemoryStore
from engram.backend.agents.memory.consolidation_worker import (
    build_consolidation_consumer,
)
from engram.backend.agents.memory.exceptions import (
    MemoryConflictError,
    MemoryNotFoundError,
)
from engram.backend.agents.memory.schema import (
    Association,
    MemoryTrace,
    MemoryType,
    OperationLog,
)
from engram.backend.agents.memory.strategies.default.decay import EbbinghausDecayPolicy
from engram.backend.agents.memory.strategies.default.retriever import HybridRetriever
from engram.backend.agents.memory.strategies.default.store import MarkdownFileStore
from engram.backend.agents.memory.stream_queue import (
    RedisStreamQueue,
    StreamConsolidationConsumer,
    StreamConsolidationQueue,
)
from engram.backend.agents.memory.types import MemoryFilter, MemoryQuery
from engram.backend.agents.memory.worker import MemoryTask, MemoryWorker

TEST_PG_DSN = os.environ.get("ENGRAM_TEST_PG_DSN", "").strip()
TEST_REDIS_URL = (
    os.environ.get("ENGRAM_TEST_REDIS_URL", "").strip()
    or os.environ.get("ENGRAM_TEST_REDIS_DSN", "").strip()
)

needs_pg = pytest.mark.skipif(
    not TEST_PG_DSN, reason="ENGRAM_TEST_PG_DSN not set; live Postgres required"
)
needs_redis = pytest.mark.skipif(
    not TEST_REDIS_URL,
    reason="ENGRAM_TEST_REDIS_URL / ENGRAM_TEST_REDIS_DSN not set; live Redis required",
)
needs_live_pg_redis = pytest.mark.skipif(
    not (TEST_PG_DSN and TEST_REDIS_URL),
    reason="ENGRAM_TEST_PG_DSN and ENGRAM_TEST_REDIS_URL required for live tiered tests",
)


# ── Helpers ──────────────────────────────────────────────────────────────────


def _make_trace(
    content: str = "phase3c-mem",
    *,
    user_id: str = "alice",
    thread_id: str = "thread-1",
    trace_id: str | None = None,
    mem_type: MemoryType = MemoryType.EPISODIC,
    strength: float = 0.85,
    importance: float = 0.7,
    extra_metadata: dict[str, Any] | None = None,
    associations: tuple[Association, ...] = (),
    operation_log: tuple[OperationLog, ...] = (),
) -> MemoryTrace:
    metadata = {"user_id": user_id, "thread_id": thread_id}
    if extra_metadata:
        metadata.update(extra_metadata)
    now = time.time()
    return MemoryTrace(
        id=trace_id or uuid.uuid4().hex,
        content=content,
        type=mem_type,
        strength=strength,
        base_strength=strength,
        decay_rate=0.1,
        access_count=1,
        last_accessed=now,
        importance=importance,
        associations=associations,
        embedding=None,
        source=f"worker:{thread_id}",
        created_at=now,
        metadata=metadata,
        operation_log=operation_log,
    )


class _FaultInjectableStore:
    """支持动态开关故障注入的分区内存存储桩（模拟 Redis 或 PG 断连与恢复）。"""

    def __init__(self, *, name: str = "store") -> None:
        self.name = name
        self.traces: dict[str, MemoryTrace] = {}
        self.down: bool = False
        self.fail_ops: set[str] = set()
        self._lock = threading.Lock()

    def _check(self, op: str) -> None:
        if self.down or op in self.fail_ops:
            raise ConnectionError(f"{self.name} unavailable during {op}")

    @staticmethod
    def _partition_of(trace: MemoryTrace) -> tuple[str, str]:
        metadata = trace.metadata or {}
        user_id = str(metadata.get("user_id", "default-user"))
        thread_id = metadata.get("thread_id")
        if not thread_id:
            source = trace.source or ""
            thread_id = source.split(":")[1] if source.startswith("worker:") else "default"
        return user_id, str(thread_id)

    def add(self, trace: MemoryTrace) -> None:
        self._check("add")
        with self._lock:
            if trace.id in self.traces:
                raise MemoryConflictError(
                    f"trace already exists: {trace.id}",
                    old_id=trace.id,
                    new_id=trace.id,
                )
            self.traces[trace.id] = trace

    def get(self, trace_id: str) -> MemoryTrace | None:
        self._check("get")
        with self._lock:
            return self.traces.get(trace_id)

    def contains(self, trace_id: str) -> bool:
        self._check("contains")
        with self._lock:
            return trace_id in self.traces

    def update(self, trace: MemoryTrace) -> None:
        self._check("update")
        with self._lock:
            if trace.id not in self.traces:
                raise MemoryNotFoundError(trace.id)
            self.traces[trace.id] = trace

    def batch_update(self, traces: list[MemoryTrace]) -> None:
        self._check("batch_update")
        with self._lock:
            for t in traces:
                if t.id not in self.traces:
                    raise MemoryNotFoundError(t.id)
            for t in traces:
                self.traces[t.id] = t

    def remove(self, trace_id: str) -> None:
        self._check("remove")
        with self._lock:
            self.traces.pop(trace_id, None)

    def list_partition(self, user_id: str, thread_id: str | None = None) -> list[str]:
        self._check("list_partition")
        with self._lock:
            out = []
            for t in self.traces.values():
                u, th = self._partition_of(t)
                if u != user_id:
                    continue
                if thread_id is not None and th != thread_id:
                    continue
                out.append(t.id)
            return out

    def remove_partition(self, user_id: str, thread_id: str | None = None) -> list[str]:
        self._check("remove_partition")
        with self._lock:
            removed = []
            for tid, t in list(self.traces.items()):
                u, th = self._partition_of(t)
                if u != user_id:
                    continue
                if thread_id is not None and th != thread_id:
                    continue
                del self.traces[tid]
                removed.append(tid)
            return removed

    def list_by_type(self, type: MemoryType) -> list[MemoryTrace]:
        self._check("list_by_type")
        with self._lock:
            return [t for t in self.traces.values() if t.type == type]

    def list_by_filter(self, filter: MemoryFilter) -> list[MemoryTrace]:
        self._check("list_by_filter")
        with self._lock:
            return list(self.traces.values())

    def list_all(self) -> list[MemoryTrace]:
        self._check("list_all")
        with self._lock:
            return list(self.traces.values())


class _ToggleableHotProxy:
    """包裹真实 RedisMemoryStore 以注入精确故障并支持无缝恢复。"""

    def __init__(self, inner: RedisMemoryStore) -> None:
        self.inner = inner
        self.down = False

    def _guard(self, op: str) -> None:
        if self.down:
            raise ConnectionError(f"injected real-redis outage during {op}")

    def add(self, trace: MemoryTrace) -> None:
        self._guard("add")
        self.inner.add(trace)

    def get(self, trace_id: str) -> MemoryTrace | None:
        self._guard("get")
        return self.inner.get(trace_id)

    def contains(self, trace_id: str) -> bool:
        self._guard("contains")
        return self.inner.contains(trace_id)

    def update(self, trace: MemoryTrace) -> None:
        self._guard("update")
        self.inner.update(trace)

    def batch_update(self, traces: list[MemoryTrace]) -> None:
        self._guard("batch_update")
        self.inner.batch_update(traces)

    def remove(self, trace_id: str) -> None:
        self._guard("remove")
        self.inner.remove(trace_id)

    def remove_partition(self, user_id: str, thread_id: str | None = None) -> list[str]:
        self._guard("remove_partition")
        return self.inner.remove_partition(user_id, thread_id)

    def list_all(self) -> list[MemoryTrace]:
        self._guard("list_all")
        return self.inner.list_all()


# ── Gate 1: 热冷层硬删除防回流强一致 ─────────────────────────────────────────


class TestHardDeleteAntiResurrection:
    def test_single_remove_redis_failure_then_recovery_never_resurrects(self) -> None:
        """单条硬删除期间 Redis 异常 → 故障期间与恢复后均绝不脏读回流，并补偿清键。"""
        hot = _FaultInjectableStore(name="redis")
        cold = _FaultInjectableStore(name="postgres")
        tiered = TieredMemoryStore(hot, cold)

        victim = _make_trace("TOP-SECRET-TO-DELETE", user_id="alice", thread_id="t1")
        survivor = _make_trace("KEEP-ME", user_id="alice", thread_id="t1")
        tiered.add(victim)
        tiered.add(survivor)

        # Redis 在硬删除瞬间故障
        hot.down = True
        tiered.remove(victim.id)

        assert cold.get(victim.id) is None
        assert victim.id in tiered.pending_hot_evictions
        # 即使绕过故障状态直查热层内部字典，旧键确实残留在热层中
        assert victim.id in hot.traces

        # 1) 故障期间读/列/层视图/召回全部屏蔽
        assert tiered.get(victim.id) is None
        assert [t.id for t in tiered.list_all()] == [survivor.id]
        assert [t.id for t in tiered.list_by_type(MemoryType.EPISODIC)] == [survivor.id]
        assert [
            t.id
            for t in tiered.list_by_filter(
                MemoryFilter(metadata_filter={"user_id": "alice"})
            )
        ] == [survivor.id]
        assert tiered.layer_of(victim.id) is None

        # 2) Redis 恢复（旧热键尚未清理）：get 绝不回流并自动补偿驱逐热键
        hot.down = False
        assert victim.id in hot.traces  # 恢复前热层残留确认
        assert tiered.get(victim.id) is None
        assert victim.id not in hot.traces  # 已完成物理补偿清理
        assert victim.id not in tiered.pending_hot_evictions

        # 3) 召回与列表同样绝不回流
        retriever = HybridRetriever(tiered, EbbinghausDecayPolicy())
        recalled = retriever.retrieve(MemoryQuery(text="TOP-SECRET-TO-DELETE", user_id="alice"))
        assert all(r.trace.id != victim.id for r in recalled)

    def test_partition_remove_redis_failure_then_recovery_compensates_all_keys(self) -> None:
        """分区硬删除期间 Redis 失败 → 恢复后 list_all/get 零回流且补偿驱逐整批热键。"""
        hot = _FaultInjectableStore(name="redis")
        cold = _FaultInjectableStore(name="postgres")
        tiered = TieredMemoryStore(hot, cold)

        a1 = _make_trace("alice-secret-1", user_id="alice", thread_id="ta")
        a2 = _make_trace("alice-secret-2", user_id="alice", thread_id="ta")
        b1 = _make_trace("bob-normal-1", user_id="bob", thread_id="tb")
        for trace in (a1, a2, b1):
            tiered.add(trace)

        hot.down = True
        removed = tiered.remove_partition("alice", "ta")
        assert sorted(removed) == sorted([a1.id, a2.id])
        assert {a1.id, a2.id}.issubset(tiered.pending_hot_evictions)
        assert a1.id in hot.traces and a2.id in hot.traces

        # 故障期不可见
        assert tiered.get(a1.id) is None
        assert tiered.get(a2.id) is None
        assert [t.id for t in tiered.list_all()] == [b1.id]

        # Redis 恢复后通过 list_all 触发批量补偿驱逐，彻底清掉残余热键
        hot.down = False
        visible = tiered.list_all()
        assert [t.id for t in visible] == [b1.id]
        assert a1.id not in hot.traces
        assert a2.id not in hot.traces
        assert not tiered.pending_hot_evictions
        assert tiered.get(a1.id) is None
        assert tiered.get(a2.id) is None
        assert tiered.get(b1.id) is not None

    def test_hot_only_ghost_never_surfaces_in_listings(self) -> None:
        """冷层为存在性真源：即使热层存在外部遗留孤键（冷层已不存在），list_* 绝不返回。"""
        hot = _FaultInjectableStore(name="redis")
        cold = _FaultInjectableStore(name="postgres")
        tiered = TieredMemoryStore(hot, cold)

        live = _make_trace("still-alive", user_id="alice", thread_id="t1")
        ghost = _make_trace("ghost-in-redis-only", user_id="alice", thread_id="t1")
        tiered.add(live)
        hot.add(ghost)  # 仅存在于热层的孤键

        assert [t.id for t in tiered.list_all()] == [live.id]
        assert [t.id for t in tiered.list_by_type(MemoryType.EPISODIC)] == [live.id]
        assert [
            t.id
            for t in tiered.list_by_filter(MemoryFilter(metadata_filter={"user_id": "alice"}))
        ] == [live.id]

    def test_concurrent_remove_and_reads_thread_safety(self) -> None:
        """多线程并发硬删除与读/列操作下 `_pending_hot_evictions` 线程安全、无竞态异常。"""
        hot = _FaultInjectableStore(name="redis")
        cold = _FaultInjectableStore(name="postgres")
        tiered = TieredMemoryStore(hot, cold)

        traces = [_make_trace(f"conc-{i}", user_id="u1", thread_id="t1") for i in range(20)]
        for t in traces:
            tiered.add(t)

        hot.down = True
        errors: list[Exception] = []

        def _deleter(chunk: list[MemoryTrace]) -> None:
            try:
                for item in chunk:
                    tiered.remove(item.id)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        def _reader() -> None:
            try:
                for item in traces:
                    tiered.get(item.id)
                tiered.list_all()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [
            threading.Thread(target=_deleter, args=(traces[:10],)),
            threading.Thread(target=_deleter, args=(traces[10:],)),
            threading.Thread(target=_reader),
            threading.Thread(target=_reader),
        ]
        for th in threads:
            th.start()
        for th in threads:
            th.join()

        assert not errors
        assert len(tiered.pending_hot_evictions) == 20
        hot.down = False
        assert tiered.list_all() == []
        assert not tiered.pending_hot_evictions
        assert hot.traces == {}

    def test_concurrent_remove_during_get_backfill_never_resurrects_hot_key(self) -> None:
        """确定性 TOCTOU：get() 从冷层读出后、回填热层前发生并发 remove()，热层绝不回流复活。"""
        hot = _FaultInjectableStore(name="redis")
        cold = _FaultInjectableStore(name="postgres")
        tiered = TieredMemoryStore(hot, cold)

        victim = _make_trace("toctou-victim", user_id="alice", thread_id="t1")
        # 仅写入冷层，强制 get() 走冷层回填路径
        cold.add(victim)

        cold_get_entered = threading.Event()
        allow_cold_get_return = threading.Event()
        orig_cold_get = cold.get

        def delayed_cold_get(trace_id: str) -> MemoryTrace | None:
            res = orig_cold_get(trace_id)
            if trace_id == victim.id:
                cold_get_entered.set()
                allow_cold_get_return.wait(timeout=3.0)
            return res

        cold.get = delayed_cold_get  # type: ignore[method-assign]
        reader_result: list[MemoryTrace | None] = []

        def _reader() -> None:
            reader_result.append(tiered.get(victim.id))

        th = threading.Thread(target=_reader)
        th.start()
        assert cold_get_entered.wait(timeout=3.0)

        # 并发硬删除发生在冷层读取完成与热层回填之间
        tiered.remove(victim.id)
        allow_cold_get_return.set()
        th.join(timeout=3.0)

        assert cold.get(victim.id) is None
        assert victim.id not in hot.traces
        assert tiered.get(victim.id) is None

    def test_hard_delete_hot_failure_survives_process_restart_never_resurrects(self) -> None:
        """删除期间 Redis 失败后进程重启（新实例内存状态清空）：热命中须校验冷层真源，绝不复活并驱逐残键。"""
        hot = _FaultInjectableStore(name="redis")
        cold = _FaultInjectableStore(name="postgres")
        tiered_before_restart = TieredMemoryStore(hot, cold)

        victim = _make_trace("must-stay-dead-after-restart", user_id="alice", thread_id="t1")
        tiered_before_restart.add(victim)

        # Redis 故障期间执行硬删除：冷层删除成功，热层残留旧键
        hot.down = True
        tiered_before_restart.remove(victim.id)
        assert cold.get(victim.id) is None
        assert victim.id in hot.traces

        # 模拟进程重启：构造全新 TieredMemoryStore（内存 _pending_hot_evictions 为空），随后 Redis 恢复
        tiered_after_restart = TieredMemoryStore(hot, cold)
        assert not tiered_after_restart.pending_hot_evictions
        hot.down = False

        # get() 与 layer_of() 均必须返回 None，并将热层残键物理驱逐
        assert tiered_after_restart.get(victim.id) is None
        assert victim.id not in hot.traces
        assert tiered_after_restart.layer_of(victim.id) is None

        # 再模拟一次残键直查 layer_of()：同样驱逐并返回 None
        hot.add(victim)
        assert tiered_after_restart.layer_of(victim.id) is None
        assert victim.id not in hot.traces

    def test_concurrent_add_and_remove_never_leaves_hot_ghost(self) -> None:
        """并发写删：add() 写冷层后暂停、期间 remove() 删除冷热层，add() 恢复后不得在热层留下幽灵记录。"""
        hot = _FaultInjectableStore(name="redis")
        cold = _FaultInjectableStore(name="postgres")
        tiered = TieredMemoryStore(hot, cold)

        ghost = _make_trace("concurrent-add-remove-victim", user_id="alice", thread_id="t1")
        cold_add_done = threading.Event()
        allow_hot_phase = threading.Event()
        orig_cold_add = cold.add

        def pausing_cold_add(trace: MemoryTrace) -> None:
            orig_cold_add(trace)
            if trace.id == ghost.id:
                cold_add_done.set()
                allow_hot_phase.wait(timeout=3.0)

        cold.add = pausing_cold_add  # type: ignore[method-assign]
        errors: list[Exception] = []

        def _writer() -> None:
            try:
                tiered.add(ghost)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        th = threading.Thread(target=_writer)
        th.start()
        assert cold_add_done.wait(timeout=3.0)

        # 并发 remove() 在 add() 写入冷层后、写热层前执行
        tiered.remove(ghost.id)
        allow_hot_phase.set()
        th.join(timeout=3.0)

        assert not errors
        assert cold.get(ghost.id) is None
        assert ghost.id not in hot.traces
        assert tiered.get(ghost.id) is None

    def test_concurrent_update_prevents_stale_read_backfill_from_overwriting_newer_value(
        self,
    ) -> None:
        """旧读延迟回填竞态：读线程取到旧冷层值 v1 后暂停，写线程更新冷热层为 v2，读线程恢复不得以 v1 覆盖热层 v2。"""
        hot = _FaultInjectableStore(name="redis")
        cold = _FaultInjectableStore(name="postgres")
        tiered = TieredMemoryStore(hot, cold)

        v1 = _make_trace("value-v1-stale", user_id="alice", thread_id="t1")
        # 仅写入冷层，迫使读线程走冷层读取 + 回填热层路径
        cold.add(v1)

        cold_get_entered = threading.Event()
        allow_backfill = threading.Event()
        orig_cold_get = cold.get

        def pausing_cold_get(trace_id: str) -> MemoryTrace | None:
            res = orig_cold_get(trace_id)
            if trace_id == v1.id and not cold_get_entered.is_set():
                cold_get_entered.set()
                allow_backfill.wait(timeout=3.0)
            return res

        cold.get = pausing_cold_get  # type: ignore[method-assign]
        read_box: list[MemoryTrace | None] = []

        def _reader() -> None:
            read_box.append(tiered.get(v1.id))

        th = threading.Thread(target=_reader)
        th.start()
        assert cold_get_entered.wait(timeout=3.0)

        # 并发更新为 v2（冷层与热层均为 v2）
        v2 = replace(v1, content="value-v2-fresh")
        tiered.update(v2)
        assert hot.traces[v1.id].content == "value-v2-fresh"

        # 放行旧读线程：不得用旧值 v1 覆盖热层 v2
        allow_backfill.set()
        th.join(timeout=3.0)

        assert cold.get(v1.id).content == "value-v2-fresh"
        assert hot.traces[v1.id].content == "value-v2-fresh"
        assert tiered.get(v1.id).content == "value-v2-fresh"

    def test_persisted_eviction_outbox_replays_and_cleans_hot_on_restart(self) -> None:
        """删除期间热层故障 -> 持久化 outbox -> 进程重启构造新 TieredMemoryStore 时自动物理清理热层残键。"""

        class _OutboxColdStore(_FaultInjectableStore):
            def __init__(self) -> None:
                super().__init__(name="postgres-outbox")
                self.outbox: set[str] = set()

            def record_pending_hot_evictions(self, trace_ids) -> None:
                self.outbox.update(trace_ids)

            def list_pending_hot_evictions(self) -> list[str]:
                return list(self.outbox)

            def clear_pending_hot_evictions(self, trace_ids) -> None:
                self.outbox.difference_update(trace_ids)

        hot = _FaultInjectableStore(name="redis")
        cold = _OutboxColdStore()
        tiered1 = TieredMemoryStore(hot, cold)

        victim = _make_trace("outbox-evict-on-boot", user_id="alice", thread_id="t1")
        tiered1.add(victim)

        hot.down = True
        tiered1.remove(victim.id)
        assert victim.id in cold.outbox
        assert victim.id in hot.traces

        # 模拟进程重启且 Redis 已恢复：仅构造新 TieredMemoryStore（不调 get/list_all）即应物理驱逐热键并清空 outbox
        hot.down = False
        tiered2 = TieredMemoryStore(hot, cold)
        assert victim.id not in hot.traces
        assert cold.outbox == set()
        assert not tiered2.pending_hot_evictions

    def test_mutation_versions_map_is_bounded(self) -> None:
        """版本号表有界容量（LRU 淘汰推进水位），长期运行不会随删除/更新 ID 无限增长。"""
        hot = _FaultInjectableStore(name="redis")
        cold = _FaultInjectableStore(name="postgres")
        tiered = TieredMemoryStore(hot, cold, max_version_entries=8)

        for i in range(40):
            t = _make_trace(f"bounded-{i}", user_id="alice", thread_id="t1")
            tiered.add(t)
            tiered.remove(t.id)

        assert len(tiered._mutation_versions) <= 8
        assert tiered._evicted_version_watermark > 0


# ── Gate 2: PG/Redis 故障降级与恢复矩阵 ──────────────────────────────────────


class TestFaultDegradationAndRecoveryMatrix:
    def test_redis_down_writes_succeed_on_cold_and_recover_without_stale_reads(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Redis 断连期间 add/update/batch_update 均落冷层且记录告警；恢复后自动回暖且不读陈旧热值。"""
        hot = _FaultInjectableStore(name="redis")
        cold = _FaultInjectableStore(name="postgres")
        tiered = TieredMemoryStore(hot, cold)

        t1 = _make_trace("v1-content", user_id="alice", thread_id="t1")
        t2 = _make_trace("batch-v1", user_id="alice", thread_id="t1")
        tiered.add(t1)
        tiered.add(t2)

        # Redis 断连
        hot.down = True
        with caplog.at_level(logging.WARNING):
            t3 = _make_trace("written-during-outage", user_id="alice", thread_id="t1")
            tiered.add(t3)

            t1_v2 = replace(t1, content="v2-updated-during-outage")
            tiered.update(t1_v2)

            t2_v2 = replace(t2, content="batch-v2-updated")
            tiered.batch_update([t2_v2])

        assert any("hot tier" in rec.message for rec in caplog.records)
        assert cold.get(t3.id).content == "written-during-outage"
        assert cold.get(t1.id).content == "v2-updated-during-outage"
        assert cold.get(t2.id).content == "batch-v2-updated"

        # 故障期读取全部走冷层最新真源
        assert tiered.get(t3.id).content == "written-during-outage"
        assert tiered.get(t1.id).content == "v2-updated-during-outage"
        assert tiered.get(t2.id).content == "batch-v2-updated"

        # Redis 恢复：旧热键仍存 v1，但读取必须返回 v2 并刷新热层，新增的 t3 回填热层
        hot.down = False
        assert hot.traces[t1.id].content == "v1-content"
        assert tiered.get(t1.id).content == "v2-updated-during-outage"
        assert hot.traces[t1.id].content == "v2-updated-during-outage"

        assert tiered.get(t3.id).content == "written-during-outage"
        assert hot.traces[t3.id].content == "written-during-outage"

        all_map = {t.id: t for t in tiered.list_all()}
        assert all_map[t2.id].content == "batch-v2-updated"
        assert hot.traces[t2.id].content == "batch-v2-updated"
        assert not tiered.pending_hot_refreshes

    def test_re_adding_previously_eviction_pending_id_clears_pending_eviction(self) -> None:
        """已标记待驱逐的 trace_id 被重新写入后，应移出 `_pending_hot_evictions`。"""
        hot = _FaultInjectableStore(name="redis")
        cold = _FaultInjectableStore(name="postgres")
        tiered = TieredMemoryStore(hot, cold)

        fixed_id = uuid.uuid4().hex
        old_t = _make_trace("old-value", trace_id=fixed_id)
        tiered.add(old_t)

        hot.down = True
        tiered.remove(fixed_id)
        assert fixed_id in tiered.pending_hot_evictions

        new_t = _make_trace("reborn-value", trace_id=fixed_id)
        tiered.add(new_t)
        assert fixed_id not in tiered.pending_hot_evictions

        hot.down = False
        got = tiered.get(fixed_id)
        assert got is not None and got.content == "reborn-value"
        assert hot.traces[fixed_id].content == "reborn-value"

    def test_cold_unreachable_writes_and_deletes_explicitly_raise(self) -> None:
        """冷层（PG）不可达时，所有写/删操作必须显式抛错，绝不静默假成功或污染热层。"""
        hot = _FaultInjectableStore(name="redis")
        cold = _FaultInjectableStore(name="postgres")
        tiered = TieredMemoryStore(hot, cold)

        existing = _make_trace("existing", user_id="alice", thread_id="t1")
        tiered.add(existing)

        cold.down = True
        new_trace = _make_trace("must-fail", user_id="alice", thread_id="t1")

        with pytest.raises(ConnectionError, match="postgres unavailable"):
            tiered.add(new_trace)
        assert new_trace.id not in hot.traces

        with pytest.raises(ConnectionError, match="postgres unavailable"):
            tiered.update(replace(existing, content="mutated"))
        assert hot.traces[existing.id].content == "existing"

        with pytest.raises(ConnectionError, match="postgres unavailable"):
            tiered.batch_update([replace(existing, content="mutated-batch")])
        assert hot.traces[existing.id].content == "existing"

        with pytest.raises(ConnectionError, match="postgres unavailable"):
            tiered.remove(existing.id)
        assert existing.id in hot.traces

        with pytest.raises(ConnectionError, match="postgres unavailable"):
            tiered.remove_partition("alice", "t1")
        assert existing.id in hot.traces


# ── Gate 3: 多租户 (user_id, thread_id) 零越权隔离 ──────────────────────────


class TestMultiTenantPartitionIsolation:
    def test_multi_user_and_thread_zero_cross_tenant_leakage(self) -> None:
        """多用户同关键词并发读写 + 按 thread/user 清除：零越权读取或误删。"""
        hot = RedisMemoryStore(fakeredis.FakeStrictRedis(decode_responses=True), ttl_seconds=60)
        cold = _FaultInjectableStore(name="cold")
        tiered = TieredMemoryStore(hot, cold)

        alice_t1 = _make_trace("shared-keyword quantum budget", user_id="alice", thread_id="t1")
        alice_t2 = _make_trace("shared-keyword quantum roadmap", user_id="alice", thread_id="t2")
        bob_t1 = _make_trace("shared-keyword quantum secret", user_id="bob", thread_id="t1")
        for trace in (alice_t1, alice_t2, bob_t1):
            tiered.add(trace)

        retriever = HybridRetriever(tiered, EbbinghausDecayPolicy())

        # 召回隔离
        alice_hits = retriever.retrieve(MemoryQuery(text="shared-keyword quantum", user_id="alice"))
        assert {r.trace.id for r in alice_hits} == {alice_t1.id, alice_t2.id}
        bob_hits = retriever.retrieve(MemoryQuery(text="shared-keyword quantum", user_id="bob"))
        assert {r.trace.id for r in bob_hits} == {bob_t1.id}

        # 按 thread 清除仅影响 alice:t1，不影响 alice:t2 与 bob:t1
        removed_t1 = tiered.remove_partition("alice", "t1")
        assert removed_t1 == [alice_t1.id]
        assert tiered.get(alice_t1.id) is None
        assert tiered.get(alice_t2.id) is not None
        assert tiered.get(bob_t1.id) is not None
        assert hot.get(alice_t1.id) is None
        assert hot.get(alice_t2.id) is not None
        assert hot.get(bob_t1.id) is not None

        # 按 user 清除 alice 全部归零，bob 热冷层完全完好
        removed_alice = tiered.remove_partition("alice")
        assert removed_alice == [alice_t2.id]
        assert tiered.list_partition("alice") == []
        assert tiered.list_by_filter(MemoryFilter(metadata_filter={"user_id": "alice"})) == []
        assert [t.id for t in tiered.list_all()] == [bob_t1.id]
        assert hot.get(bob_t1.id) is not None
        assert cold.get(bob_t1.id) is not None

    def test_cross_thread_dedup_first_origin_ownership_on_clearance(self) -> None:
        """跨 thread 去重首归属契约：同内容先在 thread-A 编码、再在 thread-B 编码共享同一 trace_id，
        清除 thread-B 保留记忆，清除 thread-A 热冷层同时硬删除。
        """
        from engram.backend.agents.memory.strategies.default.manager import (
            DefaultMemoryManager,
        )

        hot = RedisMemoryStore(fakeredis.FakeStrictRedis(decode_responses=True), ttl_seconds=60)
        cold = _FaultInjectableStore(name="cold")
        tiered = TieredMemoryStore(hot, cold)
        mgr = DefaultMemoryManager(tiered)

        t_a = mgr.encode(
            "PostgreSQL pool_size should be 20",
            MemoryType.SEMANTIC,
            source="worker:thread-A",
            metadata={"user_id": "alice", "thread_id": "thread-A"},
        )
        t_b = mgr.encode(
            "PostgreSQL pool_size should be 20",
            MemoryType.SEMANTIC,
            source="worker:thread-B",
            metadata={"user_id": "alice", "thread_id": "thread-B"},
        )
        # 幂等去重：同 id 且归属首次诞生的 thread-A
        assert t_a.id == t_b.id
        assert t_b.metadata["thread_id"] == "thread-A"

        # 清除 thread-B 不得误删归属 thread-A 的记忆
        removed_b = tiered.remove_partition("alice", "thread-B")
        assert removed_b == []
        assert tiered.get(t_a.id) is not None
        assert hot.get(t_a.id) is not None
        assert cold.get(t_a.id) is not None

        # 清除 thread-A 热冷层同时硬删除
        removed_a = tiered.remove_partition("alice", "thread-A")
        assert removed_a == [t_a.id]
        assert tiered.get(t_a.id) is None
        assert hot.get(t_a.id) is None
        assert cold.get(t_a.id) is None


# ── Gate 4: 迁移备份、校验与回滚导出 ─────────────────────────────────────────


class TestMigrationBackupVerifyRollback:
    def test_backup_verify_and_rollback_export_with_mock_pg(self, tmp_path: Path) -> None:
        """无外部依赖闭环：自动生成 .bak、verify 通过/失败检测、回滚导出无损读回。"""
        src_dir = tmp_path / "src_md"
        md = MarkdownFileStore(src_dir)
        t1 = _make_trace(
            "migration-fact-1",
            user_id="alice",
            thread_id="th-1",
            mem_type=MemoryType.SEMANTIC,
            associations=(Association(target_id="ref-1", strength=0.6, type="related"),),
            operation_log=(
                OperationLog(timestamp=1700000000.0, operation="encode", actor="worker:th-1:1"),
            ),
        )
        t2 = _make_trace(
            "migration-fact-2",
            user_id="bob",
            thread_id="th-2",
            trace_id="custom-id-with-dash-002",
            mem_type=MemoryType.PROCEDURAL,
        )
        md.add(t1)
        md.add(t2)
        original_bytes = (src_dir / "traces.md").read_bytes()

        fake_pg = _FaultInjectableStore(name="fake-pg")
        fake_pg.close = lambda: None  # type: ignore[attr-defined]

        with patch(
            "engram.backend.agents.memory.adapters.migration.PostgresMemoryStore",
            return_value=fake_pg,
        ):
            migrated, skipped = migrate_markdown_to_pg(
                str(src_dir), "postgresql://mock/db", backup=True, verify=True
            )
            assert (migrated, skipped) == (2, 0)

            # 1) 自动生成 traces.md.bak 且与源文件一致
            bak_path = src_dir / "traces.md.bak"
            assert bak_path.exists()
            assert bak_path.read_bytes() == original_bytes

            # 2) 重跑幂等
            migrated2, skipped2 = migrate_markdown_to_pg(
                str(src_dir), "postgresql://mock/db", backup=False, verify=True
            )
            assert (migrated2, skipped2) == (0, 2)

            # 3) verify_migration 精准匹配
            report = verify_migration(str(src_dir), "postgresql://mock/db")
            assert report.ok is True
            assert report.exact_match is True
            assert report.source_count == 2
            assert report.target_count == 2
            assert report.missing_in_pg == ()
            assert report.extra_in_pg == ()

            # 4) 回滚导出到新目录并由 MarkdownFileStore 无损读回
            rollback_dir = tmp_path / "rollback_md"
            exported = export_pg_to_markdown("postgresql://mock/db", str(rollback_dir))
            assert exported == 2

            # 默认禁止意外覆盖已有 traces.md；overwrite=True 时自动备份并覆盖
            with pytest.raises(FileExistsError):
                export_pg_to_markdown("postgresql://mock/db", str(rollback_dir), overwrite=False)
            assert (
                export_pg_to_markdown("postgresql://mock/db", str(rollback_dir), overwrite=True)
                == 2
            )
            assert (rollback_dir / "traces.md.bak").exists()

            restored = MarkdownFileStore(rollback_dir)
            r1 = restored.get(t1.id)
            r2 = restored.get(t2.id)
            assert r1 is not None and r1.content == "migration-fact-1"
            assert r1.type == MemoryType.SEMANTIC
            assert r1.metadata["user_id"] == "alice"
            assert len(r1.associations) == 1 and r1.associations[0].target_id == "ref-1"
            assert len(r1.operation_log) == 1 and r1.operation_log[0].operation == "encode"
            assert r2 is not None and r2.content == "migration-fact-2"
            assert r2.type == MemoryType.PROCEDURAL

            # 5) 模拟 PG 缺一条：--verify 必须检测出差异并返回退出码 1
            fake_pg.remove(t2.id)
            bad_report = verify_migration(str(src_dir), "postgresql://mock/db")
            assert bad_report.ok is False
            assert bad_report.missing_in_pg == (t2.id,)
            rc = migration_cli_main(
                ["--dsn", "postgresql://mock/db", "--traces", str(src_dir), "--dry-run", "--verify"]
            )
            assert rc == 1

            # 6) CLI --rollback-export 分支端到端验证
            cli_rollback_dir = tmp_path / "cli_rollback_md"
            rc_export = migration_cli_main(
                [
                    "--dsn",
                    "postgresql://mock/db",
                    "--rollback-export",
                    str(cli_rollback_dir),
                ]
            )
            assert rc_export == 0
            cli_restored = MarkdownFileStore(cli_rollback_dir)
            assert {t.id for t in cli_restored.list_all()} == {t1.id}

    def test_backup_returns_none_when_file_missing(self, tmp_path: Path) -> None:
        assert backup_markdown_traces(tmp_path / "nonexistent") is None


# ── Gate 5: Redis Stream 崩溃重启 reclaim_pending + 毒丸审计 ────────────────


class TestStreamCrashRecoveryAndDeadLetterAudit:
    def test_reclaim_pending_recovers_unacked_crash_leftover(self) -> None:
        """消费者拉取消息后未 ACK 即崩溃 → 重启新消费者调用 reclaim_pending 恢复并 ACK。"""
        client = fakeredis.FakeStrictRedis(decode_responses=True)
        stream_key = f"engram:test:stream:{uuid.uuid4().hex[:8]}"
        queue = StreamConsolidationQueue(client, stream_key=stream_key)

        # 初始化组后写入任务
        c1 = build_consolidation_consumer(
            client,
            handler=lambda t: None,
            consumer_name="worker-crashed",
            stream_key=stream_key,
            claim_min_idle_ms=0,
            max_retries=2,
        )
        queue.submit(
            MemoryTask(
                thread_id="th-crash",
                messages=[HumanMessage(content="recover me"), AIMessage(content="ok")],
                turn_count=7,
                user_id="alice",
            )
        )
        # 模拟 worker-crashed 拉出消息但进程被杀（未调用 xack）
        pulled = client.xreadgroup(
            c1._group, "worker-crashed", {stream_key: ">"}, count=1, block=1
        )
        assert pulled and len(pulled[0][1]) == 1
        assert c1.pending_count() == 1

        # 新消费者启动并执行 reclaim_pending
        recovered: list[MemoryTask] = []
        c2 = build_consolidation_consumer(
            client,
            handler=recovered.append,
            consumer_name="worker-restarted",
            stream_key=stream_key,
            claim_min_idle_ms=0,
            max_retries=2,
        )
        count = c2.reclaim_pending(min_idle_ms=0, max_retries=2)
        assert count == 1
        assert len(recovered) == 1
        assert recovered[0].thread_id == "th-crash"
        assert recovered[0].user_id == "alice"
        assert recovered[0].messages[0].content == "recover me"
        assert c2.pending_count() == 0
        assert c2.failed_audit_entries() == []

    def test_reclaim_pending_respects_min_idle_ms(self) -> None:
        """未超过 min_idle_ms 的在途消息不得被其他消费者抢占。"""
        client = fakeredis.FakeStrictRedis(decode_responses=True)
        stream_key = f"engram:test:idle:{uuid.uuid4().hex[:8]}"
        queue = StreamConsolidationQueue(client, stream_key=stream_key)
        c1 = StreamConsolidationConsumer(
            client, lambda t: None, consumer_name="active-worker", stream_key=stream_key
        )
        queue.submit(
            MemoryTask(thread_id="th-live", messages=[HumanMessage(content="in-flight")], turn_count=1)
        )
        client.xreadgroup(c1._group, "active-worker", {stream_key: ">"}, count=1, block=1)

        stolen: list[MemoryTask] = []
        c2 = StreamConsolidationConsumer(
            client,
            stolen.append,
            consumer_name="other-worker",
            stream_key=stream_key,
            claim_min_idle_ms=60_000,
        )
        assert c2.reclaim_pending(min_idle_ms=60_000) == 0
        assert stolen == []
        assert c2.pending_count() == 1

    def test_poison_exceeding_max_retries_audited_and_acked(self) -> None:
        """持续失败的毒丸消息超过 max_retries 后写入失败审计（DLQ + 回调）并 ACK，不阻塞后续任务。"""
        client = fakeredis.FakeStrictRedis(decode_responses=True)
        stream_key = f"engram:test:dlq:{uuid.uuid4().hex[:8]}"
        queue = RedisStreamQueue(client, stream_key=stream_key)
        audits: list[dict[str, Any]] = []
        attempts = 0

        def flaky_handler(task: MemoryTask) -> None:
            nonlocal attempts
            if task.thread_id == "poison-thread":
                attempts += 1
                raise RuntimeError("persistent poison error")

        consumer = StreamConsolidationConsumer(
            client,
            handler=flaky_handler,
            consumer_name="c-poison",
            stream_key=stream_key,
            block_ms=1,
            claim_min_idle_ms=0,
            max_retries=2,
            audit_callback=audits.append,
        )
        queue.submit(
            MemoryTask(
                thread_id="poison-thread",
                messages=[HumanMessage(content="poison")],
                turn_count=1,
                user_id="bob",
            )
        )

        # 第 1 次投递失败 -> PEL（deliveries=1）
        assert consumer.consume_once() == 0
        assert consumer.pending_count() == 1
        assert attempts == 1

        # 第 1 次重放失败 -> PEL（deliveries=2）
        assert consumer.reclaim_pending(min_idle_ms=0, max_retries=2) == 0
        assert consumer.pending_count() == 1
        assert attempts == 2

        # 第 2 次重放（第 3 次投递 > max_retries=2）失败 -> 写入失败审计并 ACK
        assert consumer.reclaim_pending(min_idle_ms=0, max_retries=2) == 0
        assert attempts == 3
        assert consumer.pending_count() == 0

        dlq_rows = consumer.failed_audit_entries()
        assert len(dlq_rows) == 1
        assert dlq_rows[0][1]["reason"] == "max_retries_exceeded"
        assert "persistent poison error" in dlq_rows[0][1]["error"]
        assert len(audits) == 1

        # 毒丸清理后，后续正常任务完全不受阻塞
        ok_seen: list[str] = []
        healthy = StreamConsolidationConsumer(
            client,
            handler=lambda t: ok_seen.append(t.thread_id),
            consumer_name="c-healthy",
            stream_key=stream_key,
            block_ms=1,
            claim_min_idle_ms=0,
        )
        queue.submit(
            MemoryTask(
                thread_id="healthy-thread",
                messages=[HumanMessage(content="healthy")],
                turn_count=2,
            )
        )
        assert healthy.consume_once() == 1
        assert ok_seen == ["healthy-thread"]
        assert healthy.pending_count() == 0

    def test_queue_level_reclaim_pending_and_pre_exceeded_audit(self) -> None:
        """队列级 `RedisStreamQueue.reclaim_pending` 与预超限条目（崩溃前已达上限）自动审计。"""
        client = fakeredis.FakeStrictRedis(decode_responses=True)
        stream_key = f"engram:test:qreclaim:{uuid.uuid4().hex[:8]}"
        queue = RedisStreamQueue(client, stream_key=stream_key)
        StreamConsolidationConsumer(
            client, lambda t: None, consumer_name="init", stream_key=stream_key
        )
        queue.submit(
            MemoryTask(thread_id="t-q", messages=[HumanMessage(content="q-msg")], turn_count=1)
        )
        client.xreadgroup("consolidators", "dead-1", {stream_key: ">"}, count=1, block=1)

        # 第一次认领成功返回条目（deliveries 变为 2）
        entries = queue.reclaim_pending("alive-1", min_idle_ms=0, max_retries=1)
        assert len(entries) == 1
        assert entries[0][1]["thread_id"] == "t-q"

        # 再次认领时 deliveries=2 > max_retries=1 -> 直接写入 DLQ 并 ACK，不再返回
        entries2 = queue.reclaim_pending("alive-2", min_idle_ms=0, max_retries=1)
        assert entries2 == []
        assert len(queue.failed_audit_entries()) == 1
        assert int(client.xpending(stream_key, "consolidators")["pending"]) == 0

    def test_dlq_write_failure_keeps_poison_entry_pending_without_ack(self) -> None:
        """DLQ XADD 失败时绝不 ACK 原消息（保留 PEL 待恢复）；DLQ 恢复后才持久化审计并 ACK。"""
        raw_client = fakeredis.FakeStrictRedis(decode_responses=True)
        stream_key = f"engram:test:dlqfail:{uuid.uuid4().hex[:8]}"
        dlq_key = f"{stream_key}:dlq"

        class _FlakyDlqClient:
            def __init__(self, inner: Any) -> None:
                self._inner = inner
                self.fail_dlq = True

            def xadd(self, name: str, fields: dict[str, Any], *args: Any, **kwargs: Any):
                if self.fail_dlq and name == dlq_key:
                    raise ConnectionError("dlq stream write failed")
                return self._inner.xadd(name, fields, *args, **kwargs)

            def __getattr__(self, item: str) -> Any:
                return getattr(self._inner, item)

        client = _FlakyDlqClient(raw_client)
        queue = StreamConsolidationQueue(client, stream_key=stream_key, dlq_stream_key=dlq_key)
        consumer = StreamConsolidationConsumer(
            client,
            handler=lambda _t: (_ for _ in ()).throw(RuntimeError("always fails")),
            consumer_name="c-dlq-fail",
            stream_key=stream_key,
            dlq_stream_key=dlq_key,
            block_ms=1,
            claim_min_idle_ms=0,
            max_retries=1,
        )
        queue.submit(
            MemoryTask(
                thread_id="poison-dlq-down",
                messages=[HumanMessage(content="must not vanish")],
                turn_count=1,
            )
        )

        # 第 1 次投递失败 -> pending (deliveries=1)
        assert consumer.consume_once() == 0
        assert consumer.pending_count() == 1

        # 第 2 次重放（deliveries=2 > max_retries=1）触发 DLQ 写入，但 DLQ 不可用 -> 绝不 ACK，仍留 PEL
        assert consumer.reclaim_pending(min_idle_ms=0, max_retries=1) == 0
        assert consumer.pending_count() == 1
        assert consumer.failed_audit_entries() == []

        # DLQ 恢复后再次重放 -> 成功写入 DLQ 并 ACK，pending 归零
        client.fail_dlq = False
        assert consumer.reclaim_pending(min_idle_ms=0, max_retries=1) == 0
        assert consumer.pending_count() == 0
        dlq_entries = consumer.failed_audit_entries()
        assert len(dlq_entries) == 1
        assert dlq_entries[0][1]["reason"] == "max_retries_exceeded"

    def test_dlq_missing_xadd_skips_ack_and_keeps_entry_pending(self) -> None:
        """当 Redis 客户端缺少 xadd 原语无法写 DLQ 时，绝不调用 xack。"""
        from engram.backend.agents.memory.stream_queue import _record_failed_audit

        acked: list[tuple[str, str, str]] = []

        class _NoXaddClient:
            def xack(self, stream_key: str, group: str, entry_id: str) -> int:
                acked.append((stream_key, group, entry_id))
                return 1

        _record_failed_audit(
            _NoXaddClient(),
            stream_key="s:main",
            dlq_stream_key="s:dlq",
            group="g1",
            consumer="c1",
            entry_id="1-0",
            fields={"thread_id": "t1"},
            times_delivered=4,
            reason="max_retries_exceeded",
            error="boom",
        )
        assert acked == []

    def test_xautoclaim_fallback_tracks_deliveries_past_max_retries_gt_2(self) -> None:
        """XAUTOCLAIM 降级路径在 max_retries=3 时持续递增本地投递次数，超限后正确写入 DLQ 并 ACK。"""

        class _AutoclaimOnlyClient:
            def __init__(self) -> None:
                self.pending: list[tuple[str, dict[str, str]]] = [
                    (
                        "1-0",
                        {
                            "thread_id": "t-auto",
                            "turn_count": "1",
                            "user_id": "alice",
                            "messages": '[{"type": "human", "content": "poison"}]',
                        },
                    )
                ]
                self.dlq: list[tuple[str, dict[str, str]]] = []
                self.acked: list[str] = []

            def xgroup_create(self, *args, **kwargs):
                return True

            def xautoclaim(self, stream_key, group, consumer, **kwargs):
                return ("0-0", list(self.pending), [])

            def xadd(self, key: str, fields: dict[str, str]):
                self.dlq.append((key, dict(fields)))
                return f"dlq-{len(self.dlq)}"

            def xack(self, stream_key: str, group: str, entry_id: str) -> int:
                self.acked.append(entry_id)
                self.pending = [(eid, f) for eid, f in self.pending if eid != entry_id]
                return 1

        stub = _AutoclaimOnlyClient()
        attempts = 0

        def _always_fail(_task: MemoryTask) -> None:
            nonlocal attempts
            attempts += 1
            raise RuntimeError("autoclaim poison")

        consumer = StreamConsolidationConsumer(
            stub,
            handler=_always_fail,
            consumer_name="c-auto",
            stream_key="s:auto",
            dlq_stream_key="s:auto:dlq",
            claim_min_idle_ms=0,
            max_retries=3,
        )

        # 第 1 次 reclaim -> deliveries=2 (<= 3)
        assert consumer.reclaim_pending(min_idle_ms=0, max_retries=3) == 0
        assert attempts == 1
        assert stub.dlq == [] and stub.acked == []

        # 第 2 次 reclaim -> deliveries=3 (<= 3)
        assert consumer.reclaim_pending(min_idle_ms=0, max_retries=3) == 0
        assert attempts == 2
        assert stub.dlq == [] and stub.acked == []

        # 第 3 次 reclaim -> deliveries=4 (> max_retries=3) -> 自动写 DLQ 并 ACK
        assert consumer.reclaim_pending(min_idle_ms=0, max_retries=3) == 0
        assert len(stub.dlq) == 1
        assert stub.dlq[0][1]["reason"] == "max_retries_exceeded"
        assert stub.acked == ["1-0"]
        assert stub.pending == []


# ── Gate 6: 进程内内存队列优雅排空与崩溃丢失窗口契约 ────────────────────────


class TestInProcessWorkerGracefulDrainAndLossWindow:
    def test_graceful_shutdown_drains_all_queued_tasks_and_logs_boundary(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """正常退出 shutdown() 必须排空所有已提交任务，且启动日志明确崩溃丢失窗口边界。"""
        manager = MagicMock()
        manager._store = MagicMock()
        manager._store.list_by_type.return_value = []
        llm = MagicMock()
        worker = MemoryWorker(manager=manager, llm=llm)

        processed_turns: list[int] = []

        def slow_process(task: MemoryTask) -> None:
            time.sleep(0.03)
            processed_turns.append(task.turn_count)

        worker._process = slow_process  # type: ignore[method-assign]

        with caplog.at_level(logging.WARNING):
            worker.start()

        assert any(
            "in-process queue mode" in rec.message and "abnormal process crash" in rec.message
            for rec in caplog.records
        )

        # 连续投递 5 个任务后立即调用 shutdown()，验证全部排空不丢
        for idx in range(1, 6):
            worker.submit(
                MemoryTask(
                    thread_id="drain-thread",
                    messages=[HumanMessage(content=f"msg-{idx}")],
                    turn_count=idx,
                )
            )

        worker.shutdown(timeout=3.0)
        assert processed_turns == [1, 2, 3, 4, 5]
        assert worker.pending_count() == 0
        assert worker._thread is None

    def test_unstarted_inprocess_queue_demonstrates_crash_loss_window(self) -> None:
        """非正常崩溃（无 shutdown、未消费）：任务仅驻留进程内存，无外部持久化副本。"""
        worker = MemoryWorker(manager=MagicMock(), llm=MagicMock())
        worker.submit(
            MemoryTask(
                thread_id="lost-on-crash",
                messages=[HumanMessage(content="volatile")],
                turn_count=1,
            )
        )
        assert worker.pending_count() == 1
        # 模拟进程崩溃丢弃内存对象后，新实例队列为空（验证文档化丢失窗口）
        restarted_worker = MemoryWorker(manager=MagicMock(), llm=MagicMock())
        assert restarted_worker.pending_count() == 0

    def test_submit_after_shutdown_is_rejected(self) -> None:
        """shutdown() 进入停止态后，后续 submit() 不得再入队幽灵任务。"""
        worker = MemoryWorker(manager=MagicMock(), llm=MagicMock())
        worker.shutdown(timeout=1.0)
        worker.submit(
            MemoryTask(
                thread_id="after-shutdown",
                messages=[HumanMessage(content="should not enqueue")],
                turn_count=1,
            )
        )
        assert worker.pending_count() == 0


# ── Live Gates: 本机真实 Postgres + 真实 Redis 全链路验收 ────────────────────


@needs_live_pg_redis
class TestLivePostgresAndRedisResilienceGates:
    def test_live_tiered_hard_delete_anti_resurrection_and_recovery_matrix(self) -> None:
        """真实 PG + 真实 Redis：硬删除防回流、故障期读写、恢复后热键补偿与零越权隔离。"""
        import redis

        run_tag = uuid.uuid4().hex[:8]
        user_a = f"p3c-alice-{run_tag}"
        user_b = f"p3c-bob-{run_tag}"

        redis_client = redis.Redis.from_url(TEST_REDIS_URL, decode_responses=True)
        real_hot = RedisMemoryStore(redis_client, ttl_seconds=120)
        hot_proxy = _ToggleableHotProxy(real_hot)
        cold = PostgresMemoryStore(TEST_PG_DSN)
        tiered = TieredMemoryStore(hot_proxy, cold)

        created_ids: list[str] = []
        try:
            a1 = _make_trace(f"live-a1-{run_tag}", user_id=user_a, thread_id="t1")
            a2 = _make_trace(f"live-a2-{run_tag}", user_id=user_a, thread_id="t2")
            b1 = _make_trace(f"live-b1-{run_tag}", user_id=user_b, thread_id="t1")
            for trace in (a1, a2, b1):
                tiered.add(trace)
                created_ids.append(trace.id)

            # 1) 真实 Redis 断连期间执行单条硬删除 + 分区硬删除 + 写入更新
            hot_proxy.down = True
            tiered.remove(a1.id)
            assert a1.id in tiered.pending_hot_evictions
            assert real_hot.contains(a1.id)  # 真实 Redis 中旧键尚残留

            removed_a2 = tiered.remove_partition(user_a, "t2")
            assert removed_a2 == [a2.id]
            assert a2.id in tiered.pending_hot_evictions
            assert real_hot.contains(a2.id)

            # 故障期间写入新记忆与更新 user_b 记忆 -> 落入真实 PG
            b2 = _make_trace(f"live-b2-outage-{run_tag}", user_id=user_b, thread_id="t1")
            tiered.add(b2)
            created_ids.append(b2.id)
            b1_v2 = replace(b1, content=f"live-b1-updated-{run_tag}")
            tiered.update(b1_v2)

            assert tiered.get(a1.id) is None
            assert tiered.get(a2.id) is None
            assert tiered.get(b1.id).content == f"live-b1-updated-{run_tag}"
            assert tiered.get(b2.id).content == f"live-b2-outage-{run_tag}"

            # 2) 真实 Redis 恢复：绝不回流，且真实 Redis 残键被物理驱逐，user_b 自动回暖为最新值
            hot_proxy.down = False
            assert tiered.get(a1.id) is None
            assert not real_hot.contains(a1.id)

            all_visible = {t.id: t for t in tiered.list_all()}
            assert a1.id not in all_visible
            assert a2.id not in all_visible
            assert not real_hot.contains(a2.id)
            assert not tiered.pending_hot_evictions

            assert all_visible[b1.id].content == f"live-b1-updated-{run_tag}"
            assert all_visible[b2.id].content == f"live-b2-outage-{run_tag}"
            assert tiered.get(b2.id).content == f"live-b2-outage-{run_tag}"
            assert real_hot.contains(b2.id)
            assert real_hot.get(b1.id).content == f"live-b1-updated-{run_tag}"

            # 3) 真实 PG outbox + 真实 Redis 跨重启物理清理验证：
            #    Redis 断连期间硬删除 b2 -> 写入 PG outbox -> 模拟重启构造新 TieredMemoryStore -> 启动自动清掉 Redis 残键
            hot_proxy.down = True
            tiered.remove(b2.id)
            assert b2.id in cold.list_pending_hot_evictions()
            assert real_hot.contains(b2.id)

            hot_proxy.down = False
            restarted_tiered = TieredMemoryStore(hot_proxy, cold)
            assert not real_hot.contains(b2.id)
            assert b2.id not in cold.list_pending_hot_evictions()
            assert restarted_tiered.get(b2.id) is None
        finally:
            from contextlib import suppress

            hot_proxy.down = False
            for tid in created_ids:
                with suppress(Exception):
                    tiered.remove(tid)
            with suppress(Exception):
                real_hot.remove_partition(user_a)
                real_hot.remove_partition(user_b)
            cold.close()
            redis_client.close()


@needs_pg
def test_live_pg_migration_backup_verify_and_rollback_export(tmp_path: Path) -> None:
    """真实 Postgres：`traces.md -> PG` 自动 .bak 备份、校验、幂等重跑与回滚导出无损还原。"""
    run_tag = uuid.uuid4().hex[:8]
    user_id = f"p3c-mig-{run_tag}"
    src_dir = tmp_path / "source_md"
    rollback_dir = tmp_path / "rollback_md"

    md = MarkdownFileStore(src_dir)
    t1 = _make_trace(
        f"pg-mig-1-{run_tag}",
        user_id=user_id,
        thread_id="mig-t1",
        mem_type=MemoryType.EPISODIC,
    )
    t2 = _make_trace(
        f"pg-mig-2-{run_tag}",
        user_id=user_id,
        thread_id="mig-t2",
        mem_type=MemoryType.SEMANTIC,
    )
    md.add(t1)
    md.add(t2)

    cold = PostgresMemoryStore(TEST_PG_DSN)
    try:
        pre_existing_count = cold.count()
        allow_extra = pre_existing_count > 0

        migrated, skipped = migrate_markdown_to_pg(
            str(src_dir),
            TEST_PG_DSN,
            backup=True,
            verify=True,
            allow_extra_in_pg=allow_extra,
        )
        assert (migrated, skipped) == (2, 0)
        assert (src_dir / "traces.md.bak").exists()

        report = verify_migration(str(src_dir), TEST_PG_DSN, allow_extra_in_pg=allow_extra)
        assert report.ok is True
        assert report.missing_in_pg == ()
        if not allow_extra:
            assert report.exact_match is True

        # 回滚导出（按本测试 user_id 分区导出以确保共享库隔离）
        exported = export_pg_to_markdown(
            TEST_PG_DSN, str(rollback_dir), user_id=user_id
        )
        assert exported == 2

        restored = MarkdownFileStore(rollback_dir)
        assert {t.id for t in restored.list_all()} == {t1.id, t2.id}
        assert restored.get(t1.id).content == f"pg-mig-1-{run_tag}"
        assert restored.get(t2.id).content == f"pg-mig-2-{run_tag}"
    finally:
        cold.remove(t1.id)
        cold.remove(t2.id)
        cold.close()


@needs_redis
def test_live_redis_stream_crash_reclaim_and_dlq_audit() -> None:
    """真实 Redis：消费者崩溃后 `reclaim_pending` 恢复 + 毒丸超重试写入 DLQ 并 ACK。"""
    import redis

    run_tag = uuid.uuid4().hex[:8]
    stream_key = f"engram:test:phase3c:stream:{run_tag}"
    dlq_key = f"{stream_key}:dlq"
    client = redis.Redis.from_url(TEST_REDIS_URL, decode_responses=True)

    try:
        queue = StreamConsolidationQueue(client, stream_key=stream_key, dlq_stream_key=dlq_key)
        c1 = build_consolidation_consumer(
            client,
            handler=lambda t: None,
            consumer_name=f"live-crash-{run_tag}",
            stream_key=stream_key,
            claim_min_idle_ms=0,
            max_retries=1,
        )

        # 1) 崩溃未 ACK → 新消费者认领恢复
        queue.submit(
            MemoryTask(
                thread_id="live-recover",
                messages=[HumanMessage(content="live crash recovery")],
                turn_count=1,
                user_id="live-alice",
            )
        )
        pulled = client.xreadgroup(
            c1._group, f"live-crash-{run_tag}", {stream_key: ">"}, count=1, block=100
        )
        assert pulled and len(pulled[0][1]) == 1
        assert c1.pending_count() == 1

        seen: list[MemoryTask] = []
        c2 = build_consolidation_consumer(
            client,
            handler=seen.append,
            consumer_name=f"live-recovered-{run_tag}",
            stream_key=stream_key,
            claim_min_idle_ms=0,
            max_retries=1,
        )
        assert c2.reclaim_pending(min_idle_ms=0, max_retries=1) == 1
        assert len(seen) == 1 and seen[0].user_id == "live-alice"
        assert c2.pending_count() == 0

        # 2) 毒丸超 max_retries=1 → 写入 DLQ 并 ACK
        def always_fail(task: MemoryTask) -> None:
            raise RuntimeError("live poison failure")

        c_fail = build_consolidation_consumer(
            client,
            handler=always_fail,
            consumer_name=f"live-poison-{run_tag}",
            stream_key=stream_key,
            claim_min_idle_ms=0,
            max_retries=1,
        )
        queue.submit(
            MemoryTask(
                thread_id="live-poison",
                messages=[HumanMessage(content="poison payload")],
                turn_count=2,
            )
        )
        assert c_fail.consume_once() == 0
        assert c_fail.pending_count() == 1  # deliveries=1

        assert c_fail.reclaim_pending(min_idle_ms=0, max_retries=1) == 0
        assert c_fail.pending_count() == 0  # deliveries=2 > max_retries=1 -> DLQ + ACK
        dlq = c_fail.failed_audit_entries()
        assert len(dlq) == 1
        assert dlq[0][1]["reason"] == "max_retries_exceeded"
    finally:
        client.delete(stream_key, dlq_key)
        client.close()
