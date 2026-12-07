"""MemoryWorker — 后台异步抽取 episodic + consolidate（L5 + Phase 3C 边界契约）。

承接 `design_docs/54` §4 Step C1 + 53 §1.3 L5 衔接。

daemon 线程 + threading.Queue + LLM 构造注入（不反向依赖 app）。
aafter_model 非阻塞 submit 任务，worker 异步处理。

持久性与丢失窗口契约（Phase 3C `memory-resilience`）：
- **优雅退出承诺**：正常关闭时调用 `shutdown(timeout=...)`，worker 会先将
  队列中已提交的巩固任务在 `timeout` 窗口内全部排空（drain）再退出线程。
- **非正常崩溃丢失窗口**：本实现为进程内内存队列（`queue.Queue` + daemon 线程），
  不具备跨进程持久化能力；若进程发生非正常崩溃（如 SIGKILL / OOM / 宿主机断电），
  内存中尚未消费完成的巩固任务将会丢失。需要崩溃恢复与 at-least-once 保证时，
  必须配置 `ENGRAM_REDIS_URL` 启用 Redis Stream 巩固队列（见 `stream_queue.py`）。

INVARIANT:
- daemon 线程（进程非正常退出时自动结束）
- 正常退出经 `shutdown(timeout=...)` 排空队列中既有任务
- 队列无界（L5 MVP，L6 加 maxsize）
- 无重试（LLM 失败 log + 跳过）
- set_turn_id 标 actor = "worker:{thread_id}:{turn_count}"
- 工具里无 LLM 原则不变（worker 在 middleware 层调 LLM，manager 仍只接受外部传入 content）
"""
from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass
from queue import Empty, Queue
from typing import Any

from langchain_core.messages import BaseMessage

from engram.backend.agents.memory.config import get_memory_config
from engram.backend.agents.memory.schema import MemoryType
from engram.backend.agents.memory.strategies.default.manager import (
    DefaultMemoryManager,
    set_turn_id,
)

logger = logging.getLogger(__name__)

_STOP_SENTINEL: Any = object()

_EXTRACT_PROMPT = """Analyze the following conversation and extract episodic memories worth remembering.
Return JSON array of {{"content": "...", "type": "episodic|semantic|procedural", "importance": 0.0-1.0}}.
Only extract noteworthy facts, decisions, or patterns. Skip trivial messages.
Return ONLY the JSON array, no preamble.

Conversation:
{conversation}
"""

_CONSOLIDATE_PROMPT = """Merge the following {n} memories into one consolidated semantic knowledge.
Return only the merged content (no preamble, no JSON).

Memories:
{memories}
"""

_MAX_CONSOLIDATE = 10  # E1 既有决策


@dataclass
class MemoryTask:
    """worker 队列任务结构。

    user_id（E2E 缺陷 C）：会话用户——encode 出的 trace metadata 携带，
    Redis/PG 分区列据此落对归属；None 时 metadata 不带 user_id
    （store 层按 "default" 分区，与旧数据一致）。
    """
    thread_id: str
    messages: list[BaseMessage]  # 最近 N 轮快照（已截断）
    turn_count: int
    user_id: str | None = None


class MemoryWorker:
    """后台 worker：异步抽取 episodic + consolidate（进程内内存队列模式）。

    lifecycle: start 启动 / submit 丢任务 / shutdown(timeout=...) 优雅排空并关闭。
    数据丢失窗口：进程非正常崩溃将丢失内存队列中未消费巩固任务，正常退出通过
    `shutdown()` 排空；跨重启持久化请配置 `ENGRAM_REDIS_URL` 使用 Redis Stream 队列。
    LLM 注入: 构造时传 llm, 避免反向依赖 app。
    错误处理: LLM 失败 log + 跳过, 不影响主流程。
    """

    def __init__(self, manager: DefaultMemoryManager, llm: Any) -> None:
        self._manager = manager
        self._llm = llm
        self._queue: Queue[Any] = Queue()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._pending_tasks = 0
        self._pending_lock = threading.Lock()

    def start(self) -> None:
        """启动 daemon 线程。幂等（已启动返既有）。"""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="memory-worker", daemon=True,
        )
        self._thread.start()
        logger.warning(
            "MemoryWorker running in in-process queue mode: graceful shutdown() "
            "drains queued tasks, but abnormal process crash will lose unconsumed "
            "consolidation tasks in memory; set ENGRAM_REDIS_URL for Redis Stream durability"
        )

    def submit(self, task: MemoryTask) -> None:
        """丢任务到队列（非阻塞）；已触发 shutdown 时原子拒绝入队防止滞留哨兵之后。"""
        with self._pending_lock:
            if self._stop.is_set():
                logger.warning(
                    "MemoryWorker.submit rejected while shutting down (thread=%s turn=%d)",
                    task.thread_id,
                    task.turn_count,
                )
                return
            self._pending_tasks += 1
            self._queue.put(task)

    def pending_count(self) -> int:
        """尚未处理完成的内存队列任务数（含处理中与排队中）。"""
        with self._pending_lock:
            return self._pending_tasks

    def shutdown(self, timeout: float = 5.0) -> None:
        """优雅排空（drain）队列中已提交的巩固任务并在 timeout 内关闭线程。"""
        with self._pending_lock:
            already_stopping = self._stop.is_set()
            self._stop.set()
            thread = self._thread
            if not already_stopping and thread is not None and thread.is_alive():
                self._queue.put(_STOP_SENTINEL)
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
            remaining = self.pending_count()
            if thread.is_alive() or remaining > 0:
                logger.warning(
                    "MemoryWorker shutdown timed out after %.2fs with %d pending task(s) undrained",
                    timeout,
                    remaining,
                )
            if not thread.is_alive():
                self._thread = None
        else:
            self._thread = None

    def _run(self) -> None:
        while True:
            try:
                item = self._queue.get(timeout=0.1)
            except Empty:
                if self._stop.is_set():
                    break
                continue
            if item is _STOP_SENTINEL:
                self._queue.task_done()
                break
            try:
                self._process(item)
            except Exception:
                logger.exception("MemoryWorker task failed")
            finally:
                with self._pending_lock:
                    self._pending_tasks = max(0, self._pending_tasks - 1)
                self._queue.task_done()

    def _cool_hot_tier(self) -> int:
        """Cool forgotten, weak, or excess hot traces into cold-only residency."""
        store = getattr(self._manager, "_store", None)
        cool_fn = getattr(store, "cool_hot_tier", None) if store is not None else None
        if not callable(cool_fn):
            return 0
        config = get_memory_config()
        decay_policy = getattr(self._manager, "_decay_policy", None)
        try:
            return int(
                cool_fn(
                    max_hot_entries=getattr(config, "hot_max_entries", 50),
                    min_strength=getattr(config, "hot_min_strength", 0.35),
                    decay_policy=decay_policy,
                )
                or 0
            )
        except Exception:
            logger.warning("worker: cool_hot_tier failed", exc_info=True)
            return 0

    def _process(self, task: MemoryTask) -> None:
        """单任务处理:抽取 + consolidate。"""
        set_turn_id(f"worker:{task.thread_id}:{task.turn_count}")
        try:
            self._extract_and_encode(task)
            # consolidate 查 store 总量,不依赖本轮抽取结果
            self._maybe_consolidate(task)
            self._cool_hot_tier()
        finally:
            set_turn_id(None)

    def consolidate_now(self, task: MemoryTask, *, force: bool = True) -> dict[str, Any]:
        """Synchronously extract (when messages provided) and consolidate memories."""
        set_turn_id(f"worker:{task.thread_id}:{task.turn_count}")
        try:
            encoded_ids = self._extract_and_encode(task) if task.messages else []
            if isinstance(getattr(self._manager, "_last_cooled_count", None), int):
                self._manager._last_cooled_count = 0
            consolidated = self._maybe_consolidate(task, force=force)
            manager_cooled = (
                self._manager._last_cooled_count
                if consolidated > 0
                and isinstance(getattr(self._manager, "_last_cooled_count", None), int)
                else 0
            )
            cooled_count = manager_cooled + self._cool_hot_tier()
            return {
                "encoded_ids": encoded_ids,
                "encoded_count": len(encoded_ids),
                "consolidated": consolidated,
                "cooled_count": cooled_count,
            }
        finally:
            set_turn_id(None)

    @staticmethod
    def _extract_json_payload(text: str) -> str:
        """Strip markdown code fences and extract the first JSON array or object."""
        cleaned = (text or "").strip()
        fence_match = re.search(
            r"```(?:json)?\s*\n?(.*?)\n?```",
            cleaned,
            flags=re.DOTALL | re.IGNORECASE,
        )
        if fence_match:
            cleaned = fence_match.group(1).strip()

        arr_idx = cleaned.find("[")
        obj_idx = cleaned.find("{")
        candidates = [idx for idx in (arr_idx, obj_idx) if idx != -1]
        if not candidates:
            return cleaned

        start = min(candidates)
        decoder = json.JSONDecoder()
        try:
            _, end_offset = decoder.raw_decode(cleaned[start:])
            return cleaned[start : start + end_offset]
        except json.JSONDecodeError:
            open_ch = cleaned[start]
            close_ch = "]" if open_ch == "[" else "}"
            if cleaned.startswith(open_ch):
                end = cleaned.rfind(close_ch)
                if end > start:
                    return cleaned[start : end + 1]
            return cleaned

    def _extract_and_encode(self, task: MemoryTask) -> list[str]:
        """LLM 抽取 episodic + manager.encode。返 encoded trace id 列表。"""
        conversation = self._format_messages(task.messages)
        prompt = _EXTRACT_PROMPT.format(conversation=conversation)
        try:
            response = self._llm.invoke(prompt)
            content = response.content if hasattr(response, "content") else str(response)
            items = json.loads(self._extract_json_payload(content))
        except (json.JSONDecodeError, Exception) as exc:  # noqa: BLE001
            logger.warning(f"worker: LLM extract failed (not JSON): {exc}")
            return []

        if not isinstance(items, list):
            logger.warning(f"worker: LLM extract not list, got {type(items)}")
            return []

        ids: list[str] = []
        # 归属 metadata（E2E 缺陷 C/D）：user_id/thread_id 进 trace metadata，
        # Redis 分区键与 PG 分区列据此落对（redis_store._partition_of 读它）
        ownership: dict = {"thread_id": task.thread_id}
        if task.user_id is not None:
            ownership["user_id"] = task.user_id
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                trace = self._manager.encode(
                    content=str(item["content"]),
                    type=MemoryType(item.get("type", "episodic")),
                    importance=float(item.get("importance", 0.5)),
                    source=f"worker:{task.thread_id}",
                    metadata=dict(ownership),
                )
                ids.append(trace.id)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"worker: encode failed for item {item}: {exc}")
        return ids

    def _maybe_consolidate(self, task: MemoryTask, *, force: bool = False) -> int:
        """检查 consolidate 条件 + LLM 生成 merged + manager.consolidate。

        查 store 中非 forgotten episodic trace 总量,
        总量 ≥ threshold 时取最旧 max=10 条做 consolidate。
        force=True 时只要求 >= 2 条即可合并。
        """
        config = get_memory_config()
        threshold = int(config.phase2.get("trigger_every_n_turns", 3))

        # 查 store 中所有非 forgotten episodic trace(不是单轮候选数)
        # E2E 缺陷 C：按用户过滤候选——不同用户的记忆不互相合并；
        # user_id=None（CLI 单用户/旧路径）时保持全局（兼容）。
        all_episodic = [
            t for t in self._manager._store.list_by_type(MemoryType.EPISODIC)
            if not t.metadata.get("forgotten")
        ]
        if task.user_id is not None:
            all_episodic = [
                t for t in all_episodic
                if (t.metadata.get("user_id") or "default-user") == task.user_id
            ]
        if not force and len(all_episodic) < threshold:
            return 0

        # 取最旧的 max=10 条(按 created_at 升序,旧记忆优先合并)
        all_episodic.sort(key=lambda t: t.created_at)
        to_consolidate = all_episodic[:_MAX_CONSOLIDATE]
        if len(to_consolidate) < 2:
            return 0

        memories_text = "\n".join(f"- {t.content}" for t in to_consolidate)
        prompt = _CONSOLIDATE_PROMPT.format(n=len(to_consolidate), memories=memories_text)
        try:
            response = self._llm.invoke(prompt)
            raw_merged = response.content if hasattr(response, "content") else str(response)
            payload = self._extract_json_payload(raw_merged)
            merged = raw_merged.strip()
            if payload.startswith("{"):
                try:
                    parsed = json.loads(payload)
                    if isinstance(parsed, dict):
                        for key in ("content", "merged", "summary", "text"):
                            if parsed.get(key):
                                merged = str(parsed[key]).strip()
                                break
                except json.JSONDecodeError:
                    pass
            elif payload != raw_merged.strip() and not (
                raw_merged.strip().startswith("{") or raw_merged.strip().startswith("[")
            ):
                merged = payload.strip()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"worker: LLM consolidate failed: {exc}")
            return 0

        try:
            self._manager.consolidate(
                [t.id for t in to_consolidate], merged, user_id=task.user_id,
            )
            logger.info(
                f"worker: consolidated {len(to_consolidate)} episodic traces "
                f"into 1 semantic (thread={task.thread_id} turn={task.turn_count})"
            )
            return len(to_consolidate)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"worker: consolidate failed: {exc}")
            return 0

    @staticmethod
    def _format_messages(messages: list[BaseMessage]) -> str:
        """格式化 messages 为 LLM 输入文本。"""
        lines: list[str] = []
        for m in messages:
            role = m.__class__.__name__
            content = m.content if isinstance(m.content, str) else str(m.content)
            lines.append(f"{role}: {content}")
        return "\n".join(lines)
