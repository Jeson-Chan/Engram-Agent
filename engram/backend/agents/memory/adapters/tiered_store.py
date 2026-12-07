"""TieredMemoryStore - hot(Redis TTL) + cold(Postgres sediment) composite (issue 07).

Two-tier memory read/write & resilience semantics (Phase 3C):
- add/update/batch_update: dual write, COLD FIRST (sediment is the durability
  truth; cold failure raises immediately), then hot (best-effort; Redis failure
  logs a warning without blocking writes and marks stale hot keys for refresh)
- get: checks pending hot evictions / refreshes first so hard-deleted traces
  NEVER resurrect from Redis after transient outages; normal hot hit returns
  immediately (low latency); miss falls to cold and back-fills hot best-effort
- remove / remove_partition: cold first (failure raises), then hot; if hot
  deletion fails, trace IDs are recorded in `_pending_hot_evictions` so all
  read/list paths mask them and perform compensatory eviction once hot recovers
- listing (list_all / list_by_type / list_by_filter): cold is the existence
  truth; hot only overrides traces that still exist in cold and are not pending
  eviction/refresh
- read-refresh TTL of the hot tier is preserved via its own get()
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable
import logging
import threading
import time
from typing import Any

from engram.backend.agents.memory.exceptions import (
    MemoryConflictError,
    MemoryNotFoundError,
)
from engram.backend.agents.memory.schema import MemoryTrace, MemoryType
from engram.backend.agents.memory.types import MemoryFilter

logger = logging.getLogger(__name__)


_DEFAULT_MAX_VERSION_ENTRIES = 16384


class TieredMemoryStore:
    """Hot + cold composite implementing the MemoryStore Protocol."""

    def __init__(
        self,
        hot,
        cold,
        *,
        max_version_entries: int = _DEFAULT_MAX_VERSION_ENTRIES,
    ) -> None:
        """hot: RedisMemoryStore-like with TTL; cold: PostgresMemoryStore-like."""
        self._hot = hot
        self._cold = cold
        self._eviction_lock = threading.Lock()
        # Hard-deleted trace IDs whose hot-tier deletion failed; masked on all
        # reads/lists, persisted to cold outbox when supported, and replayed on startup.
        self._pending_hot_evictions: set[str] = set()
        # Live trace IDs whose cold write succeeded while hot write failed;
        # reads bypass stale hot entries and refresh hot once Redis recovers.
        self._pending_hot_refreshes: set[str] = set()
        # Bounded per-trace monotonic mutation generation map (covers add/update/remove)
        # to fence stale cold->hot backfills and concurrent write/delete races without
        # unbounded memory growth over long uptime.
        self._max_version_entries = max(1, int(max_version_entries))
        self._global_mutation_version: int = 0
        self._evicted_version_watermark: int = 0
        self._mutation_versions: OrderedDict[str, int] = OrderedDict()

        # 启动时加载冷层持久化 outbox 并立即尽力重放物理驱逐，确保重启后 Redis 残键得到清理
        self._load_persisted_evictions()
        if self._pending_hot_evictions:
            self._flush_pending_hot_evictions()

    def _mutation_version(self, trace_id: str) -> int:
        with self._eviction_lock:
            return self._mutation_versions.get(trace_id, self._evicted_version_watermark)

    def _bump_mutation_version_locked(self, trace_id: str) -> int:
        """必须在持有 `_eviction_lock` 时调用；推进单调版本号并维持有界容量。"""
        self._global_mutation_version += 1
        ver = self._global_mutation_version
        self._mutation_versions[trace_id] = ver
        self._mutation_versions.move_to_end(trace_id)
        while len(self._mutation_versions) > self._max_version_entries:
            _old_id, old_ver = self._mutation_versions.popitem(last=False)
            if old_ver > self._evicted_version_watermark:
                self._evicted_version_watermark = old_ver
        return ver

    def _load_persisted_evictions(self) -> None:
        lister = getattr(self._cold, "list_pending_hot_evictions", None)
        if not callable(lister):
            return
        try:
            persisted = list(lister())
        except Exception:
            logger.warning(
                "failed to load persisted pending hot evictions on startup",
                exc_info=True,
            )
            return
        if persisted:
            with self._eviction_lock:
                self._pending_hot_evictions.update(persisted)

    def _persist_pending_evictions(self, trace_ids: Iterable[str]) -> None:
        recorder = getattr(self._cold, "record_pending_hot_evictions", None)
        if not callable(recorder):
            return
        ids = [tid for tid in trace_ids if tid]
        if not ids:
            return
        try:
            recorder(ids)
        except Exception:
            logger.warning(
                "failed to persist %d pending hot evictions to cold outbox",
                len(ids),
                exc_info=True,
            )

    def _clear_persisted_evictions(self, trace_ids: Iterable[str]) -> None:
        clearer = getattr(self._cold, "clear_pending_hot_evictions", None)
        if not callable(clearer):
            return
        ids = [tid for tid in trace_ids if tid]
        if not ids:
            return
        try:
            clearer(ids)
        except Exception:
            logger.warning(
                "failed to clear %d pending hot evictions from cold outbox",
                len(ids),
                exc_info=True,
            )

    def _cold_exists(self, trace_id: str) -> bool:
        """以冷层为存在性真源校验 trace_id 是否仍存活（跨进程重启防复活）。"""
        contains_fn = getattr(self._cold, "contains", None)
        if callable(contains_fn):
            return bool(contains_fn(trace_id))
        return self._cold.get(trace_id) is not None

    def _backfill_hot_if_unmodified(
        self,
        trace: MemoryTrace,
        *,
        expected_version: int,
        prefer_update: bool,
    ) -> bool:
        """仅在期间未发生并发写/删时执行冷->热写入/回填；若写后检测到并发变更则立即驱逐热键防陈旧覆盖或复活。"""
        if self._mutation_version(trace.id) != expected_version:
            return False
        ok = self._write_hot_upsert(trace, prefer_update=prefer_update)
        if not ok:
            return False
        if self._mutation_version(trace.id) != expected_version:
            # 写入期间发生并发 update()/remove()：立即驱逐热键，避免旧值覆盖新值或已删记录复活
            if not self._try_evict_hot_id(trace.id):
                with self._eviction_lock:
                    self._pending_hot_evictions.add(trace.id)
                self._persist_pending_evictions((trace.id,))
            return False
        return True

    @property
    def hot(self):
        return self._hot

    @property
    def cold(self):
        return self._cold

    @property
    def pending_hot_evictions(self) -> frozenset[str]:
        with self._eviction_lock:
            return frozenset(self._pending_hot_evictions)

    @property
    def pending_hot_refreshes(self) -> frozenset[str]:
        with self._eviction_lock:
            return frozenset(self._pending_hot_refreshes)

    def shutdown(self) -> None:
        """Delegate closes to both tiers (DefaultMemoryProvider.shutdown
        duck-types via hasattr, so the PG pool / redis client actually close)."""
        for store in (self._hot, self._cold):
            closer = getattr(store, "shutdown", None) or getattr(store, "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception:
                    logger.debug("tiered store tier close failed", exc_info=True)

    # ---- protocol methods ----

    def add(self, trace: MemoryTrace) -> None:
        pre_ver = self._mutation_version(trace.id)
        self._cold.add(trace)  # sediment first (durability); failure must propagate
        with self._eviction_lock:
            if self._mutation_versions.get(trace.id, self._evicted_version_watermark) != pre_ver:
                # 并发 remove()/update() 在 cold.add 期间已变更该记录：不得覆盖热层或清待驱逐集合
                return
            my_ver = self._bump_mutation_version_locked(trace.id)
            was_pending_evict = trace.id in self._pending_hot_evictions
            self._pending_hot_evictions.discard(trace.id)
        if was_pending_evict:
            self._clear_persisted_evictions((trace.id,))
        if self._backfill_hot_if_unmodified(
            trace, expected_version=my_ver, prefer_update=False
        ):
            with self._eviction_lock:
                self._pending_hot_refreshes.discard(trace.id)
            self._flush_pending_hot_evictions()
        elif self._mutation_version(trace.id) == my_ver:
            with self._eviction_lock:
                self._pending_hot_refreshes.add(trace.id)

    def get(self, trace_id: str) -> MemoryTrace | None:
        # 1. Hard-deleted traces pending hot eviction MUST NEVER resurrect from hot.
        if self._is_pending_eviction(trace_id):
            self._try_evict_hot_id(trace_id)
            ver0 = self._mutation_version(trace_id)
            trace = self._cold.get(trace_id)
            if trace is None:
                return None
            # Only backfill if somehow re-created in cold and eviction cleared without concurrent mutation
            if not self._is_pending_eviction(trace_id):
                self._backfill_hot_if_unmodified(
                    trace, expected_version=ver0, prefer_update=False
                )
            return trace

        # 2. Opportunistically drain any pending hot evictions once hot recovers.
        if self.pending_hot_evictions:
            self._flush_pending_hot_evictions()

        # 3. Traces updated/added during hot outage: cold has the newer truth.
        if self._is_pending_refresh(trace_id):
            ver0 = self._mutation_version(trace_id)
            trace = self._cold.get(trace_id)
            if trace is None:
                with self._eviction_lock:
                    self._pending_hot_refreshes.discard(trace_id)
                if not self._try_evict_hot_id(trace_id):
                    with self._eviction_lock:
                        self._pending_hot_evictions.add(trace_id)
                    self._persist_pending_evictions((trace_id,))
                return None
            if self._backfill_hot_if_unmodified(
                trace, expected_version=ver0, prefer_update=True
            ):
                with self._eviction_lock:
                    self._pending_hot_refreshes.discard(trace_id)
            return trace

        # 4. Normal two-tier read path: hot is best-effort, cold is durable existence truth.
        try:
            trace = self._hot.get(trace_id)
        except Exception:
            logger.warning(
                "hot tier get failed for trace_id=%s; falling back to cold tier",
                trace_id,
                exc_info=True,
            )
            trace = None
        if trace is not None:
            # 跨进程/重启防复活：热命中前必须以冷层存在性为准；若冷层已硬删则立即驱逐残余热键
            if not self._cold_exists(trace_id):
                if not self._try_evict_hot_id(trace_id):
                    with self._eviction_lock:
                        self._pending_hot_evictions.add(trace_id)
                    self._persist_pending_evictions((trace_id,))
                return None
            return trace  # hot hit verified against cold truth (TTL refreshed by hot.get)

        ver0 = self._mutation_version(trace_id)
        trace = self._cold.get(trace_id)
        if trace is not None:
            # cold hit -> back-fill the hot tier only if no concurrent update/delete occurred
            self._backfill_hot_if_unmodified(
                trace, expected_version=ver0, prefer_update=False
            )
        return trace

    def update(self, trace: MemoryTrace) -> None:
        pre_ver = self._mutation_version(trace.id)
        self._cold.update(trace)  # cold first; failure must propagate
        with self._eviction_lock:
            if self._mutation_versions.get(trace.id, self._evicted_version_watermark) != pre_ver:
                return
            my_ver = self._bump_mutation_version_locked(trace.id)
            was_pending_evict = trace.id in self._pending_hot_evictions
            self._pending_hot_evictions.discard(trace.id)
        if was_pending_evict:
            self._clear_persisted_evictions((trace.id,))
        if self._backfill_hot_if_unmodified(
            trace, expected_version=my_ver, prefer_update=True
        ):
            with self._eviction_lock:
                self._pending_hot_refreshes.discard(trace.id)
            self._flush_pending_hot_evictions()
        elif self._mutation_version(trace.id) == my_ver:
            with self._eviction_lock:
                self._pending_hot_refreshes.add(trace.id)

    def batch_update(self, traces: list[MemoryTrace]) -> None:
        pre_vers = {trace.id: self._mutation_version(trace.id) for trace in traces}
        self._cold.batch_update(traces)  # cold first; failure must propagate
        if not traces:
            return
        my_vers: dict[str, int] = {}
        cleared_evictions: list[str] = []
        with self._eviction_lock:
            for trace in traces:
                if (
                    self._mutation_versions.get(trace.id, self._evicted_version_watermark)
                    == pre_vers[trace.id]
                ):
                    my_vers[trace.id] = self._bump_mutation_version_locked(trace.id)
                    if trace.id in self._pending_hot_evictions:
                        self._pending_hot_evictions.discard(trace.id)
                        cleared_evictions.append(trace.id)
        if cleared_evictions:
            self._clear_persisted_evictions(cleared_evictions)
        hot_failed = False
        for idx, trace in enumerate(traces):
            expected_ver = my_vers.get(trace.id)
            if expected_ver is None or self._mutation_version(trace.id) != expected_ver:
                continue
            if self._backfill_hot_if_unmodified(
                trace, expected_version=expected_ver, prefer_update=True
            ):
                with self._eviction_lock:
                    self._pending_hot_refreshes.discard(trace.id)
            elif self._mutation_version(trace.id) == expected_ver:
                hot_failed = True
                with self._eviction_lock:
                    for remaining in traces[idx:]:
                        rem_ver = my_vers.get(remaining.id)
                        if rem_ver is not None and (
                            self._mutation_versions.get(
                                remaining.id, self._evicted_version_watermark
                            )
                            == rem_ver
                        ):
                            self._pending_hot_refreshes.add(remaining.id)
                break
        if not hot_failed:
            self._flush_pending_hot_evictions()

    def remove(self, trace_id: str) -> None:
        self._cold.remove(trace_id)  # cold first; failure must propagate
        with self._eviction_lock:
            self._bump_mutation_version_locked(trace_id)
            self._pending_hot_refreshes.discard(trace_id)
        try:
            self._hot.remove(trace_id)  # idempotent per protocol
        except Exception:
            with self._eviction_lock:
                self._pending_hot_evictions.add(trace_id)
            self._persist_pending_evictions((trace_id,))
            logger.warning(
                "hot tier remove failed for trace_id=%s; queued for compensatory"
                " eviction (cold is truth)",
                trace_id,
                exc_info=True,
            )
            return
        with self._eviction_lock:
            self._pending_hot_evictions.discard(trace_id)
        self._clear_persisted_evictions((trace_id,))

    def remove_partition(
        self, user_id: str, thread_id: str | None = None
    ) -> list[str]:
        """按分区批量删除：cold（真源）先删，hot 失败则登记待驱逐补偿集合并持久化至冷层 outbox。

        cold 不可达时显式抛错；hot 异常不阻断但将全部已删 trace_id 记录至
        `_pending_hot_evictions` 与 outbox，在后续读/列路径及重启后自动补偿驱逐。
        """
        removed: list[str] = []
        remover = getattr(self._cold, "remove_partition", None)
        if callable(remover):
            removed = list(remover(user_id, thread_id))
        else:
            for tid in self.list_partition(user_id, thread_id):
                self._cold.remove(tid)
                removed.append(tid)
        if removed:
            with self._eviction_lock:
                for tid in removed:
                    self._bump_mutation_version_locked(tid)
                self._pending_hot_refreshes.difference_update(removed)
        try:
            hot_remover = getattr(self._hot, "remove_partition", None)
            if callable(hot_remover):
                hot_remover(user_id, thread_id)
            else:
                for tid in removed:
                    self._hot.remove(tid)
        except Exception:
            if removed:
                with self._eviction_lock:
                    self._pending_hot_evictions.update(removed)
                self._persist_pending_evictions(removed)
            logger.warning(
                "hot tier partition removal failed (user=%s thread=%s,"
                " pending_evictions=%d); queued for compensatory eviction"
                " (cold is truth)",
                user_id,
                thread_id,
                len(removed),
                exc_info=True,
            )
        else:
            if removed:
                with self._eviction_lock:
                    self._pending_hot_evictions.difference_update(removed)
                self._clear_persisted_evictions(removed)
        return removed

    def list_partition(
        self, user_id: str, thread_id: str | None = None
    ) -> list[str]:
        """分区定位（预览）：cold 为全量真源，定位只看 cold。"""
        lister = getattr(self._cold, "list_partition", None)
        if callable(lister):
            return list(lister(user_id, thread_id))
        # cold 无分区原语时按分区谓词过滤（与各 store _partition_of 同语义）
        out: list[str] = []
        for trace in self._cold.list_all():
            metadata = getattr(trace, "metadata", None) or {}
            t_user = str(metadata.get("user_id", "default-user"))
            t_thread = metadata.get("thread_id")
            if not t_thread:
                source = trace.source or ""
                t_thread = (
                    source.split(":")[1]
                    if source.startswith("worker:") else "default"
                )
            if t_user != user_id:
                continue
            if thread_id is not None and str(t_thread) != thread_id:
                continue
            out.append(trace.id)
        return out

    def list_by_type(self, type: MemoryType) -> list[MemoryTrace]:
        return [t for t in self.list_all() if t.type == type]

    def list_by_filter(self, filter: MemoryFilter) -> list[MemoryTrace]:
        return [
            t for t in self.list_all()
            if self._match(t, filter)
        ]

    def list_all(self) -> list[MemoryTrace]:
        """Cold is the existence truth; hot only overrides traces still present
        in cold and not pending eviction/refresh. Hot tier is best-effort."""
        self._flush_pending_hot_evictions()
        self._flush_pending_hot_refreshes()

        merged: dict[str, MemoryTrace] = {}
        for trace in self._cold.list_all():
            merged[trace.id] = trace

        pending_evictions = self.pending_hot_evictions
        pending_refreshes = self.pending_hot_refreshes
        try:
            for trace in self._hot.list_all():
                if trace.id in pending_evictions:
                    self._try_evict_hot_id(trace.id)
                    continue
                if trace.id not in merged:
                    # Cold is existence truth: never resurrect hot-only ghosts; opportunistically evict
                    self._try_evict_hot_id(trace.id)
                    continue
                if trace.id in pending_refreshes:
                    # Cold holds a newer write that hot missed while down
                    continue
                merged[trace.id] = trace
        except Exception:
            logger.warning(
                "hot tier list_all failed; returning cold tier view only",
                exc_info=True,
            )
        return list(merged.values())

    # ---- 只读层视图（gateway-client-api / 记忆查询，design.md 决策 6） ----

    def layer_of(self, trace_id: str) -> str | None:
        """trace 当前所在层："hot" / "cold" / None（不存在）。

        review medium：存在探测走无副作用路径——RedisMemoryStore.contains
        （get() 命中会刷新 TTL：浏览/统计不该给热层续命，破坏热→冷冷却；
        miss 还会触发 _lazy_forget 写操作）。热层无 contains 能力时回退 get。
        待驱逐/待刷新项不信任热层视图，直接以冷层真源为准。
        """
        if self._is_pending_eviction(trace_id):
            self._try_evict_hot_id(trace_id)
            return "cold" if self._cold.get(trace_id) is not None else None
        if self._is_pending_refresh(trace_id):
            return "cold" if self._cold.get(trace_id) is not None else None

        hot_contains = getattr(self._hot, "contains", None)
        hot_present = False
        try:
            if callable(hot_contains):
                hot_present = bool(hot_contains(trace_id))
            else:
                hot_present = self._hot.get(trace_id) is not None
        except Exception:
            logger.debug("hot tier layer_of probe failed for %s", trace_id, exc_info=True)
        if hot_present:
            # 冷层为存在性真源：跨重启残余热键不得伪装为存活热数据
            if not self._cold_exists(trace_id):
                if not self._try_evict_hot_id(trace_id):
                    with self._eviction_lock:
                        self._pending_hot_evictions.add(trace_id)
                return None
            return "hot"
        if self._cold_exists(trace_id):
            return "cold"
        return None

    def iter_views(self) -> list[tuple[MemoryTrace, str | None]]:
        """(trace, layer) 全量视图——list_all 的层标注版（Memory Explorer 用）。

        review performance：热层 id 集一次取出再标注（每条 layer_of 都是
        两次远程 GET；list_all 已拉过全部热 trace——直接建 set）。
        """
        traces = self.list_all()
        blocked = self.pending_hot_evictions | self.pending_hot_refreshes
        hot_ids: set[str] | None = None
        try:
            hot_contains = getattr(self._hot, "contains", None)
            if callable(hot_contains):
                hot_ids = {
                    trace.id for trace in self._hot.list_all()
                    if trace.id not in blocked
                }
        except Exception:  # noqa: BLE001
            hot_ids = None
        out: list[tuple[MemoryTrace, str | None]] = []
        for trace in traces:
            if hot_ids is not None and trace.id in hot_ids:
                out.append((trace, "hot"))
            else:
                out.append((trace, self.layer_of(trace.id)))
        return out

    def cool_hot_tier(
        self,
        *,
        max_hot_entries: int = 50,
        min_strength: float = 0.35,
        decay_policy: Any = None,
        now: float | None = None,
    ) -> int:
        """Demote forgotten, weak, or excess hot traces to cold-only residency.

        Only removes keys from the hot tier (`self._hot`); never deletes from
        `self._cold` and never records `_pending_hot_evictions`.
        """
        try:
            hot_traces = list(self._hot.list_all())
        except Exception:
            logger.warning("cool_hot_tier failed to list hot traces", exc_info=True)
            return 0

        if not hot_traces:
            return 0

        ts = time.time() if now is None else float(now)
        compute_strength = (
            getattr(decay_policy, "compute_strength", None)
            if decay_policy is not None
            else None
        )

        def _eff_strength(trace: MemoryTrace) -> float:
            if callable(compute_strength):
                return float(compute_strength(trace, ts))
            return float(trace.strength)

        cool_ids: list[str] = []
        survivors: list[tuple[MemoryTrace, float]] = []
        threshold = float(min_strength)
        for tr in hot_traces:
            s = _eff_strength(tr)
            if bool((tr.metadata or {}).get("forgotten")) or s < threshold:
                cool_ids.append(tr.id)
            else:
                survivors.append((tr, s))

        cap = max(1, int(max_hot_entries))
        if len(survivors) > cap:
            survivors.sort(
                key=lambda item: (
                    item[0].last_accessed,
                    item[0].importance,
                    item[1],
                    item[0].created_at,
                ),
                reverse=True,
            )
            for tr, _s in survivors[cap:]:
                cool_ids.append(tr.id)

        cooled = 0
        for tid in cool_ids:
            if self._try_evict_hot_id(tid):
                cooled += 1
        return cooled

    # ---- internals ----

    def _is_pending_eviction(self, trace_id: str) -> bool:
        with self._eviction_lock:
            return trace_id in self._pending_hot_evictions

    def _is_pending_refresh(self, trace_id: str) -> bool:
        with self._eviction_lock:
            return trace_id in self._pending_hot_refreshes

    def _try_evict_hot_id(self, trace_id: str) -> bool:
        """Best-effort compensatory removal of a single trace from hot tier."""
        try:
            self._hot.remove(trace_id)
        except Exception:
            logger.debug(
                "compensatory hot eviction still failing for trace_id=%s",
                trace_id,
                exc_info=True,
            )
            return False
        with self._eviction_lock:
            self._pending_hot_evictions.discard(trace_id)
        self._clear_persisted_evictions((trace_id,))
        return True

    def _flush_pending_hot_evictions(self) -> int:
        """Drain pending hot evictions on a best-effort, fail-fast basis."""
        pending = self.pending_hot_evictions
        if not pending:
            return 0
        evicted_ids: list[str] = []
        for trace_id in pending:
            try:
                self._hot.remove(trace_id)
            except Exception:
                logger.warning(
                    "compensatory hot eviction paused (%d remaining; hot still unreachable)",
                    len(pending) - len(evicted_ids),
                    exc_info=True,
                )
                break
            with self._eviction_lock:
                self._pending_hot_evictions.discard(trace_id)
            evicted_ids.append(trace_id)
        if evicted_ids:
            self._clear_persisted_evictions(evicted_ids)
        return len(evicted_ids)

    def _flush_pending_hot_refreshes(self) -> int:
        """Refresh stale hot entries from cold truth on a best-effort, fail-fast basis."""
        pending = self.pending_hot_refreshes
        if not pending:
            return 0
        refreshed = 0
        for trace_id in pending:
            ver0 = self._mutation_version(trace_id)
            cold_trace = self._cold.get(trace_id)
            if cold_trace is None:
                if self._try_evict_hot_id(trace_id):
                    with self._eviction_lock:
                        self._pending_hot_refreshes.discard(trace_id)
                    refreshed += 1
                else:
                    with self._eviction_lock:
                        self._pending_hot_evictions.add(trace_id)
                        self._pending_hot_refreshes.discard(trace_id)
                    self._persist_pending_evictions((trace_id,))
                    break
                continue
            if self._backfill_hot_if_unmodified(
                cold_trace, expected_version=ver0, prefer_update=True
            ):
                with self._eviction_lock:
                    self._pending_hot_refreshes.discard(trace_id)
                refreshed += 1
            elif self._mutation_version(trace_id) != ver0:
                # 期间已被并发更新/删除，移除待刷新标记即可，不必中断剩余刷新
                with self._eviction_lock:
                    self._pending_hot_refreshes.discard(trace_id)
            else:
                break
        return refreshed

    def _write_hot_upsert(self, trace: MemoryTrace, *, prefer_update: bool) -> bool:
        """Write/update a single trace in hot tier without failing caller on hot errors."""
        if prefer_update:
            try:
                self._hot.update(trace)
                return True
            except MemoryNotFoundError:
                try:
                    self._hot.add(trace)
                    return True
                except Exception:
                    logger.warning(
                        "hot tier backfill add failed for trace_id=%s; cold is truth",
                        trace.id,
                        exc_info=True,
                    )
                    return False
            except Exception:
                logger.warning(
                    "hot tier update failed for trace_id=%s; cold is truth",
                    trace.id,
                    exc_info=True,
                )
                return False

        try:
            self._hot.add(trace)
            return True
        except MemoryConflictError:
            try:
                self._hot.update(trace)
                return True
            except Exception:
                logger.warning(
                    "hot tier conflict-update failed for trace_id=%s; cold is truth",
                    trace.id,
                    exc_info=True,
                )
                return False
        except Exception:  # noqa: BLE001
            logger.warning(
                "hot tier add failed for trace_id=%s; cold is truth",
                trace.id,
                exc_info=True,
            )
            return False

    @staticmethod
    def _match(trace: MemoryTrace, filter: MemoryFilter) -> bool:
        import time as _t

        if filter.type_filter is not None and trace.type != filter.type_filter:
            return False
        if trace.strength < filter.min_strength:
            return False
        if (
            filter.max_age_hours is not None
            and (_t.time() - trace.created_at) / 3600.0 > filter.max_age_hours
        ):
            return False
        for key, value in (filter.metadata_filter or {}).items():
            if trace.metadata.get(key) != value:
                return False
        return True
