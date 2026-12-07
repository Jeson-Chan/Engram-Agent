"""冷热分层 store 测试 — TieredMemoryStore 组合语义 + 冷层兜底一致性。

- 组合逻辑：内存 fake（协议桩）做热/冷双层，无外部依赖
- 冷层 PG：ENGRAM_TEST_PG_DSN 配置时 live 真跑（docker postgres）
- 迁移：MarkdownFileStore 存量 → 冷层导入（live）
- 演示语义：flush 热层后召回不缺（冷层兜底 + 回填）——live 全链路
"""

from __future__ import annotations

import os
import time
import uuid

import pytest

from engram.backend.agents.memory.adapters.tiered_store import TieredMemoryStore
from engram.backend.agents.memory.exceptions import MemoryNotFoundError
from engram.backend.agents.memory.schema import MemoryTrace, MemoryType
from engram.backend.agents.memory.types import MemoryFilter

TEST_PG_DSN = os.environ.get("ENGRAM_TEST_PG_DSN", "").strip()

needs_pg = pytest.mark.skipif(
    not TEST_PG_DSN, reason="ENGRAM_TEST_PG_DSN not set; live Postgres required"
)


def _trace(content: str = "mem", **kw) -> MemoryTrace:
    defaults = dict(
        id=uuid.uuid4().hex,
        content=content,
        type=MemoryType.EPISODIC,
        created_at=time.time(),
        strength=0.7,
        source="worker:thread-x:1",
    )
    defaults.update(kw)
    return MemoryTrace(**defaults)


class _FakeStore:
    """协议桩：dict 内存实现（add 冲突 / update 缺失语义与真 store 一致）。"""

    def __init__(self) -> None:
        self.traces: dict = {}

    def add(self, trace) -> None:
        if trace.id in self.traces:
            from engram.backend.agents.memory.exceptions import MemoryConflictError

            raise MemoryConflictError(
                "trace already exists: " + trace.id, old_id=trace.id, new_id=trace.id)
        self.traces[trace.id] = trace

    def get(self, trace_id):
        return self.traces.get(trace_id)

    def update(self, trace) -> None:
        if trace.id not in self.traces:
            raise MemoryNotFoundError(trace.id)
        self.traces[trace.id] = trace

    def batch_update(self, traces):
        for t in traces:
            self.update(t)

    def remove(self, trace_id) -> None:
        self.traces.pop(trace_id, None)

    def list_by_type(self, type):
        return [t for t in self.traces.values() if t.type == type]

    def list_by_filter(self, flt):
        return [t for t in self.traces.values()]

    def list_all(self):
        return list(self.traces.values())


# ── 组合逻辑（无外部依赖） ───────────────────────────────────

def test_dual_write_sediments_cold_first() -> None:
    """add 双写：冷层（沉淀 truth）+ 热层都拿到。"""
    hot, cold = _FakeStore(), _FakeStore()
    tiered = TieredMemoryStore(hot, cold)
    t = _trace("dual")
    tiered.add(t)
    assert cold.get(t.id) is not None
    assert hot.get(t.id) is not None


def test_hot_miss_falls_to_cold_and_backfills() -> None:
    """热 miss → 冷查 → 回填热层（trace 重新变热）。"""
    hot, cold = _FakeStore(), _FakeStore()
    tiered = TieredMemoryStore(hot, cold)
    t = _trace("fallback")
    tiered.add(t)
    hot.remove(t.id)  # 模拟 TTL 过期/FLUSHDB
    assert hot.get(t.id) is None  # 热层已无
    got = tiered.get(t.id)  # 冷层兜底
    assert got is not None and got.content == "fallback"
    assert hot.get(t.id) is not None  # 回填后热层又有


def test_flush_hot_recall_still_complete() -> None:
    """冷热一致性核心：清空热层后 list_all 召回不缺（冷层兜底）。"""
    hot, cold = _FakeStore(), _FakeStore()
    tiered = TieredMemoryStore(hot, cold)
    ids = []
    for i in range(5):
        t = _trace("memory-%d" % i)
        tiered.add(t)
        ids.append(t.id)
    hot.traces.clear()  # FLUSHDB
    assert len(tiered.list_all()) == 5  # 冷层全量兜底
    for tid in ids:
        assert tiered.get(tid) is not None


def test_hot_version_wins_in_listing() -> None:
    """list_all 合并：热层版本（更新）优先于冷层旧版本。"""
    hot, cold = _FakeStore(), _FakeStore()
    tiered = TieredMemoryStore(hot, cold)
    t = _trace("v1")
    tiered.add(t)
    strengthened = t.with_strength(0.95, time.time())
    tiered.update(strengthened)  # 双写更新
    # 模拟热层丢/冷层旧：手撸冷层旧版本
    cold.traces[t.id] = t
    listed = {x.id: x for x in tiered.list_all()}
    assert listed[t.id].strength == 0.95  # 热层（新）胜出
    assert len(listed) == 1  # 不重复


def test_hot_failure_falls_through_to_cold() -> None:
    """review fix regression: hot tier raising must not mask the cold fallback."""
    class _ExplodingHot(_FakeStore):
        def get(self, trace_id):
            raise ConnectionError("redis down")

        def list_all(self):
            raise ConnectionError("redis down")

        def add(self, trace):
            raise ConnectionError("redis down")

    hot, cold = _ExplodingHot(), _FakeStore()
    tiered = TieredMemoryStore(hot, cold)
    t = _trace("durable")
    cold.add(t)
    # get: hot explodes -> cold fallback still succeeds (backfill swallowed)
    got = tiered.get(t.id)
    assert got is not None and got.content == "durable"
    # list_all: hot explodes -> cold full listing still returns
    assert len(tiered.list_all()) == 1

def test_tiered_shutdown_delegates_to_tiers() -> None:
    """review fix regression: shutdown delegates to both tiers (no resource leak)."""
    closed = []

    class _ClosingStore(_FakeStore):
        def close(self):
            closed.append("close")

    class _ShuttingStore(_FakeStore):
        def shutdown(self):
            closed.append("shutdown")

    tiered = TieredMemoryStore(_ClosingStore(), _ShuttingStore())
    tiered.shutdown()
    assert sorted(closed) == ["close", "shutdown"]


def test_remove_dual_delete() -> None:
    hot, cold = _FakeStore(), _FakeStore()
    tiered = TieredMemoryStore(hot, cold)
    t = _trace("gone")
    tiered.add(t)
    tiered.remove(t.id)
    assert tiered.get(t.id) is None
    assert hot.get(t.id) is None and cold.get(t.id) is None


def test_cool_hot_tier_demotes_forgotten_weak_and_overflow_preserves_cold() -> None:
    """cool_hot_tier 仅驱逐 Redis 热层，冷层完整保留；get() 可重新热回填。"""
    import fakeredis

    from engram.backend.agents.memory.adapters.redis_store import RedisMemoryStore

    hot = RedisMemoryStore(fakeredis.FakeStrictRedis(decode_responses=True), ttl_seconds=86400)
    cold = _FakeStore()
    tiered = TieredMemoryStore(hot, cold)

    now = time.time()
    forgotten = _trace(
        "forgotten trace",
        strength=0.9,
        importance=0.9,
        last_accessed=now,
        metadata={"forgotten": True},
    )
    weak = _trace(
        "weak trace",
        strength=0.2,
        importance=0.9,
        last_accessed=now,
    )
    old_survivor = _trace(
        "old survivor",
        strength=0.8,
        importance=0.4,
        last_accessed=now - 200,
    )
    top_1 = _trace(
        "top 1",
        strength=0.7,
        importance=0.9,
        last_accessed=now - 10,
    )
    top_2 = _trace(
        "top 2",
        strength=0.6,
        importance=0.8,
        last_accessed=now - 50,
    )
    for tr in (forgotten, weak, old_survivor, top_1, top_2):
        tiered.add(tr)

    cooled = tiered.cool_hot_tier(max_hot_entries=2, min_strength=0.35, now=now)
    assert cooled == 3

    # Cooled traces evicted from hot ONLY; cold preserved and layer_of == "cold"
    for tid in (forgotten.id, weak.id, old_survivor.id):
        assert hot.contains(tid) is False
        assert cold.get(tid) is not None
        assert tiered.layer_of(tid) == "cold"

    # Top 2 survivors remain hot
    for tid in (top_1.id, top_2.id):
        assert hot.contains(tid) is True
        assert tiered.layer_of(tid) == "hot"

    # No pending_hot_evictions polluted by cooling
    assert tiered.pending_hot_evictions == frozenset()

    # get() on cooled trace promotes/back-fills back to hot
    promoted = tiered.get(old_survivor.id)
    assert promoted is not None and promoted.content == "old survivor"
    assert tiered.layer_of(old_survivor.id) == "hot"


def test_cool_hot_tier_uses_decay_policy_and_tolerates_hot_errors() -> None:
    """decay_policy.compute_strength 决定有效强度；热层移除失败不删冷层也不入 pending_hot_evictions。"""
    class _FixedDecay:
        def compute_strength(self, trace: MemoryTrace, now: float) -> float:
            return 0.1 if "stale" in trace.content else 0.8

    hot, cold = _FakeStore(), _FakeStore()
    tiered = TieredMemoryStore(hot, cold)
    stale = _trace("stale memory", strength=0.9)
    fresh = _trace("fresh memory", strength=0.9)
    tiered.add(stale)
    tiered.add(fresh)

    cooled = tiered.cool_hot_tier(max_hot_entries=10, min_strength=0.35, decay_policy=_FixedDecay())
    assert cooled == 1
    assert tiered.layer_of(stale.id) == "cold"
    assert tiered.layer_of(fresh.id) == "hot"
    assert cold.get(stale.id) is not None

    # Hot remove error must not pollute pending_hot_evictions or delete cold
    def _boom(_tid: str) -> None:
        raise ConnectionError("redis down")

    hot.remove = _boom  # type: ignore[method-assign]
    assert tiered.cool_hot_tier(max_hot_entries=10, min_strength=0.9) == 0
    assert tiered.pending_hot_evictions == frozenset()
    assert cold.get(fresh.id) is not None


# ── 分区批量删除（memory-management-ui 任务 1.4） ────────────

class _PartitionedStore(_FakeStore):
    """带分区原语的协议桩（与真 store 的 remove_partition/list_partition 同语义）。"""

    def _partition_of(self, trace) -> tuple:
        metadata = trace.metadata or {}
        user_id = str(metadata.get("user_id", "default-user"))
        thread_id = metadata.get("thread_id")
        if not thread_id:
            source = trace.source or ""
            thread_id = source.split(":")[1] if source.startswith("worker:") else "default"
        return user_id, str(thread_id)

    def list_partition(self, user_id, thread_id=None):
        out = []
        for t in self.traces.values():
            u, th = self._partition_of(t)
            if u != user_id or (thread_id is not None and th != thread_id):
                continue
            out.append(t.id)
        return out

    def remove_partition(self, user_id, thread_id=None):
        removed = self.list_partition(user_id, thread_id)
        for tid in removed:
            self.traces.pop(tid, None)
        return removed


def test_remove_partition_cold_then_hot() -> None:
    """分区删除双删：cold（真源）与 hot 同步清空，返回 cold 删除列表。"""
    hot, cold = _PartitionedStore(), _PartitionedStore()
    tiered = TieredMemoryStore(hot, cold)
    a1 = _trace("t-aaa 1", source="worker:thread-aaa:1")
    a2 = _trace("t-aaa 2", source="worker:thread-aaa:2")
    b1 = _trace("t-bbb 1", source="worker:thread-bbb:1")
    for t in (a1, a2, b1):
        tiered.add(t)

    removed = tiered.remove_partition("default-user", "thread-aaa")
    assert sorted(removed) == sorted([a1.id, a2.id])
    assert cold.list_partition("default-user", "thread-aaa") == []
    assert hot.list_partition("default-user", "thread-aaa") == []
    assert [t.id for t in tiered.list_all()] == [b1.id]


def test_remove_partition_hot_failure_tolerated() -> None:
    """hot 分区删除抛异常不向上抛：cold 真源删除完成（list_all 容错同方向）。"""

    class _ExplodingHot(_PartitionedStore):
        def remove_partition(self, user_id, thread_id=None):
            raise RuntimeError("hot tier down")

    hot, cold = _ExplodingHot(), _PartitionedStore()
    tiered = TieredMemoryStore(hot, cold)
    a1 = _trace("t-aaa 1", source="worker:thread-aaa:1")
    b1 = _trace("t-bbb 1", source="worker:thread-bbb:1")
    for t in (a1, b1):
        tiered.add(t)

    removed = tiered.remove_partition("default-user", "thread-aaa")
    assert removed == [a1.id]
    assert cold.get(a1.id) is None
    assert cold.get(b1.id) is not None


def test_list_partition_falls_back_to_partition_predicate() -> None:
    """cold 无 list_partition 原语时：按分区谓词过滤 list_all（容错降级）。"""
    cold = _FakeStore()  # 无 list_partition
    tiered = TieredMemoryStore(_FakeStore(), cold)
    a1 = _trace("t-aaa 1", source="worker:thread-aaa:1")
    b1 = _trace("t-bbb 1", source="worker:thread-bbb:1")
    cold.add(a1)
    cold.add(b1)
    assert tiered.list_partition("default-user", "thread-aaa") == [a1.id]
    assert sorted(tiered.list_partition("default-user")) == sorted([a1.id, b1.id])


# ── live（docker PG + fakeredis 全链路） ──────────────────────

@needs_pg
def test_live_pg_cold_tier_roundtrip() -> None:
    """真 PG 冷层：协议 CRUD roundtrip + 幂等迁移跳过。"""

    from engram.backend.agents.memory.adapters.pg_store import PostgresMemoryStore

    cold = PostgresMemoryStore(TEST_PG_DSN)
    try:
        t = _trace("cold-roundtrip")
        cold.add(t)
        got = cold.get(t.id)
        assert got is not None and got.content == "cold-roundtrip"
        # list_by_filter metadata
        flt = MemoryFilter(min_strength=0.0)
        assert any(x.id == t.id for x in cold.list_by_filter(flt))
        cold.remove(t.id)
        assert cold.get(t.id) is None
        # remove 幂等
        cold.remove(t.id)
    finally:
        cold.close()


@needs_pg
def test_live_pg_remove_partition() -> None:
    """真 PG 分区删除（memory-management-ui 任务 1.1）：单语句 RETURNING，
    thread/user 两档粒度，相邻分区完好，幂等。"""
    from engram.backend.agents.memory.adapters.pg_store import PostgresMemoryStore

    cold = PostgresMemoryStore(TEST_PG_DSN)
    try:
        a1 = _trace("pg-part-aaa-1", source="worker:thread-aaa:1")
        a2 = _trace("pg-part-aaa-2", source="worker:thread-aaa:2")
        b1 = _trace("pg-part-bbb-1", source="worker:thread-bbb:1")
        for t in (a1, a2, b1):
            cold.add(t)

        # 预览定位与删除同一谓词
        assert sorted(cold.list_partition("default-user", "thread-aaa")) == sorted([a1.id, a2.id])
        removed = cold.remove_partition("default-user", "thread-aaa")
        assert sorted(removed) == sorted([a1.id, a2.id])
        assert cold.list_partition("default-user", "thread-aaa") == []
        assert [t.id for t in cold.list_all()] == [b1.id]

        # user 粒度 + 幂等
        removed = cold.remove_partition("default-user")
        assert removed == [b1.id]
        assert cold.remove_partition("default-user") == []
        assert cold.list_all() == []
    finally:
        cold.close()


@needs_pg
def test_live_flush_hot_recall_from_cold() -> None:
    """演示主轴：fakeredis 热 + 真 PG 冷，FLUSHDB 后召回不缺且回填。"""
    import fakeredis

    from engram.backend.agents.memory.adapters.pg_store import PostgresMemoryStore
    from engram.backend.agents.memory.adapters.redis_store import RedisMemoryStore

    hot = RedisMemoryStore(fakeredis.FakeStrictRedis(), ttl_seconds=30)
    cold = PostgresMemoryStore(TEST_PG_DSN)
    tiered = TieredMemoryStore(hot, cold)
    try:
        for i in range(3):
            tiered.add(_trace("flush-demo-%d" % i))
        hot._client.flushdb()  # 热层全清
        # 冷层兜底：召回不缺
        got = tiered.list_all()
        contents = sorted(t.content for t in got)
        assert contents == ["flush-demo-0", "flush-demo-1", "flush-demo-2"]
        # get 触发回填（热层重新变热）
        one = got[0]
        assert tiered.get(one.id) is not None
        assert hot.get(one.id) is not None
    finally:
        for t in list(tiered.list_all()):
            tiered.remove(t.id)  # 清理演示数据
        cold.close()


@needs_pg
def test_live_markdown_migration(tmp_path) -> None:
    """traces.md 存量迁移：MarkdownFileStore 写入 → migrate → 冷层全量 + 幂等跳过。"""
    from engram.backend.agents.memory.adapters.migration import migrate_markdown_to_pg
    from engram.backend.agents.memory.adapters.pg_store import PostgresMemoryStore
    from engram.backend.agents.memory.strategies.default.store import MarkdownFileStore

    root = tmp_path / ("migration-test-" + uuid.uuid4().hex[:6])
    md = MarkdownFileStore(str(root))
    t1 = _trace("legacy-1", id=uuid.uuid4().hex)
    t2 = _trace("legacy-2", id=uuid.uuid4().hex)
    md.add(t1)
    md.add(t2)

    cold = PostgresMemoryStore(TEST_PG_DSN)
    try:
        migrated, skipped = migrate_markdown_to_pg(str(root), TEST_PG_DSN)
        assert (migrated, skipped) == (2, 0)
        assert cold.get(t1.id).content == "legacy-1"
        # 重跑幂等：已存在跳过
        migrated2, skipped2 = migrate_markdown_to_pg(str(root), TEST_PG_DSN)
        assert (migrated2, skipped2) == (0, 2)
    finally:
        cold.remove(t1.id)
        cold.remove(t2.id)
        cold.close()
        import shutil

        shutil.rmtree(root, ignore_errors=True)
