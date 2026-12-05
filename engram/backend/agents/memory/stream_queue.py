"""Redis Stream 记忆巩固队列 — 生产者/消费者组（issue 08 + Phase 3C 恢复加固）。

替换进程内 queue.Queue + 守护线程：
- 生产（Web 进程）：submit() → XADD（事件落 Stream 即持久，Web 重启不丢）
- 消费（巩固 worker 进程）：XREADGROUP ">" 读新消息 → 处理 → XACK；
  消费失败不 ack → 留在 PEL（pending entries list），重启后经
  `reclaim_pending()`（XPENDING + XCLAIM / XAUTOCLAIM）认领重放（at-least-once）
- 毒丸与最大重试防护：超过 `max_retries` 仍失败（或载荷损坏无法解析）的消息
  写入失败审计流（DLQ: `{stream_key}:dlq`）+ 日志/回调审计后显式 XACK，
  避免单个毒丸消息永久阻塞巩固队列
- 断线续传：消费者组偏移量在 Redis 侧（group last-delivered-id），
  重启从 ">" 只拿新消息 + 认领本组 pending 的旧消息——不重不漏

无 Redis 时（ENGRAM_REDIS_URL 未配）回退进程内 queue.Queue（见 worker.py）。
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from typing import Any

from langchain_core.messages import BaseMessage

from engram.backend.agents.memory.worker import MemoryTask

logger = logging.getLogger(__name__)

STREAM_KEY = "engram:mem:consolidate"
DEAD_LETTER_STREAM_KEY = f"{STREAM_KEY}:dlq"
GROUP_NAME = "consolidators"
CLAIM_MIN_IDLE_MS = 30_000  # pending 超过 30s 未 ack 视为孤儿（崩溃残留），可认领重放
DEFAULT_MAX_RETRIES = 3  # 初始投递之外的最大重试认领次数，超过后转入失败审计并 ACK


def _text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return str(value)


def _decode_fields(fields: dict[Any, Any] | None) -> dict[str, str]:
    if not fields:
        return {}
    return {_text(k): _text(v) for k, v in fields.items()}


def _messages_to_json(messages: list[BaseMessage]) -> list[dict[str, Any]]:
    """BaseMessage 列表 → 可 JSON 化的结构（type + content + ToolMessage 专有字段）。"""
    out: list[dict[str, Any]] = []
    for m in messages:
        content = m.content if isinstance(m.content, str) else str(m.content)
        item: dict[str, Any] = {"type": m.__class__.__name__, "content": content}
        if m.__class__.__name__ == "ToolMessage":
            item["tool_call_id"] = getattr(m, "tool_call_id", "")
            if getattr(m, "name", None):
                item["name"] = m.name
        out.append(item)
    return out


def _messages_from_json(items: list[dict]) -> list[BaseMessage]:
    """JSON 结构 → BaseMessage 列表（HumanMessage/AIMessage/ToolMessage 还原）。"""
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

    mapping = {
        "HumanMessage": HumanMessage,
        "AIMessage": AIMessage,
        "ToolMessage": ToolMessage,
    }
    out = []
    for item in items:
        cls = mapping.get(item.get("type", ""), HumanMessage)
        kwargs: dict = {"content": item.get("content", "")}
        if cls is ToolMessage:
            kwargs["tool_call_id"] = item.get("tool_call_id", "")
            if item.get("name"):
                kwargs["name"] = item["name"]
        out.append(cls(**kwargs))
    return out


def _record_failed_audit(
    client: Any,
    *,
    stream_key: str,
    dlq_stream_key: str,
    group: str,
    consumer: str,
    entry_id: str,
    fields: dict[str, Any] | None,
    times_delivered: int,
    reason: str,
    error: Any,
    audit_callback: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, str]:
    """写入失败审计（DLQ Stream + 日志 + 可选回调）并 ACK 原消息以防毒丸阻塞。"""
    decoded = _decode_fields(fields)
    audit_record = {
        "original_entry_id": str(entry_id),
        "stream": stream_key,
        "group": group,
        "consumer": consumer,
        "times_delivered": str(times_delivered),
        "reason": reason,
        "error": str(error),
        "failed_at": f"{time.time():.6f}",
        "payload": json.dumps(decoded, ensure_ascii=False),
    }
    logger.error(
        "stream entry %s moved to failed audit (reason=%s deliveries=%d consumer=%s): %s",
        entry_id,
        reason,
        times_delivered,
        consumer,
        error,
    )
    dlq_persisted = False
    if hasattr(client, "xadd"):
        try:
            client.xadd(dlq_stream_key, audit_record)
            dlq_persisted = True
        except Exception:
            logger.exception(
                "failed to write audit record for entry %s to %s; keeping entry pending (not ACKed)",
                entry_id,
                dlq_stream_key,
            )
    else:
        logger.error(
            "stream client lacks xadd; cannot persist audit record for entry %s to %s"
            " (keeping entry pending, not ACKed)",
            entry_id,
            dlq_stream_key,
        )
    if audit_callback is not None:
        try:
            audit_callback(dict(audit_record))
        except Exception as cb_exc:
            logger.warning("stream failed audit callback raised: %s", cb_exc, exc_info=True)
    if dlq_persisted:
        client.xack(stream_key, group, entry_id)
    else:
        logger.warning(
            "skipped XACK for entry %s because DLQ %s write did not succeed; entry remains pending",
            entry_id,
            dlq_stream_key,
        )
    return audit_record


def _reclaim_pending_entries(
    client: Any,
    *,
    stream_key: str,
    dlq_stream_key: str,
    group: str,
    consumer: str,
    min_idle_ms: int,
    max_retries: int,
    count: int,
    audit_callback: Callable[[dict[str, Any]], None] | None = None,
    fallback_deliveries: dict[str, int] | None = None,
) -> list[tuple[str, dict[str, str], int]]:
    """检查并认领超期未 ACK 消息；超过 max_retries 的消息写入失败审计并 ACK。

    兼容 fakeredis 与真实 Redis（优先 XPENDING + XCLAIM 获取精确投递次数，
    缺少该原语的轻量测试桩降级为 XAUTOCLAIM）。
    返回 `[(entry_id, fields, delivery_count), ...]`。
    """
    if hasattr(client, "xpending_range") and hasattr(client, "xclaim"):
        try:
            pending = client.xpending_range(
                stream_key,
                group,
                min="-",
                max="+",
                count=max(count * 4, count),
            )
        except Exception:  # noqa: BLE001
            return []

        reclaimed: list[tuple[str, dict[str, str], int]] = []
        for item in pending or []:
            entry_id = _text(item["message_id"])
            idle_ms = int(item.get("time_since_delivered", 0))
            deliveries = int(item.get("times_delivered", 1))
            if idle_ms < min_idle_ms:
                continue

            if deliveries > max_retries:
                fields: dict[str, str] = {}
                try:
                    if hasattr(client, "xrange"):
                        rows = client.xrange(stream_key, min=entry_id, max=entry_id)
                        if rows:
                            fields = _decode_fields(rows[0][1])
                except Exception:  # noqa: BLE001
                    fields = {}
                _record_failed_audit(
                    client,
                    stream_key=stream_key,
                    dlq_stream_key=dlq_stream_key,
                    group=group,
                    consumer=consumer,
                    entry_id=entry_id,
                    fields=fields,
                    times_delivered=deliveries,
                    reason="max_retries_exceeded",
                    error=(
                        f"pending entry exceeded max_retries={max_retries} "
                        f"(times_delivered={deliveries})"
                    ),
                    audit_callback=audit_callback,
                )
                continue

            if len(reclaimed) >= count:
                continue

            try:
                claimed = client.xclaim(
                    stream_key,
                    group,
                    consumer,
                    min_idle_time=min_idle_ms,
                    message_ids=[entry_id],
                )
            except Exception:
                logger.debug("xclaim failed for entry %s", entry_id, exc_info=True)
                continue
            for claimed_id, raw_fields in claimed or []:
                reclaimed.append(
                    (_text(claimed_id), _decode_fields(raw_fields), deliveries + 1)
                )
        return reclaimed

    # 降级路径：最小测试桩未实现 xpending_range/xclaim 时使用 xautoclaim，并递增本地投递计数防毒丸死循环
    try:
        result = client.xautoclaim(
            stream_key,
            group,
            consumer,
            min_idle_time=min_idle_ms,
            start_id="0-0",
            count=count,
        )
    except Exception:  # noqa: BLE001
        return []
    entries = result[1] if len(result) >= 2 else []
    reclaimed_fallback: list[tuple[str, dict[str, str], int]] = []
    for eid, raw_f in entries or []:
        entry_id = _text(eid)
        decoded_f = _decode_fields(raw_f)
        if fallback_deliveries is not None:
            deliveries = fallback_deliveries.get(entry_id, 1) + 1
            fallback_deliveries[entry_id] = deliveries
            if len(fallback_deliveries) > 10_000:
                oldest = next(iter(fallback_deliveries))
                fallback_deliveries.pop(oldest, None)
        else:
            deliveries = 2
        if deliveries > max_retries:
            _record_failed_audit(
                client,
                stream_key=stream_key,
                dlq_stream_key=dlq_stream_key,
                group=group,
                consumer=consumer,
                entry_id=entry_id,
                fields=decoded_f,
                times_delivered=deliveries,
                reason="max_retries_exceeded",
                error=(
                    f"pending entry exceeded max_retries={max_retries} "
                    f"(times_delivered={deliveries})"
                ),
                audit_callback=audit_callback,
            )
            if fallback_deliveries is not None:
                fallback_deliveries.pop(entry_id, None)
            continue
        reclaimed_fallback.append((entry_id, decoded_f, deliveries))
    return reclaimed_fallback


class StreamConsolidationQueue:
    """生产者侧：submit → XADD。Web 进程持有（bootstrap 装配）。"""

    def __init__(
        self,
        client: Any,
        *,
        stream_key: str = STREAM_KEY,
        dlq_stream_key: str | None = None,
    ) -> None:
        self._client = client
        self._stream_key = stream_key
        self._dlq_stream_key = dlq_stream_key or f"{stream_key}:dlq"
        self._fallback_deliveries: dict[str, int] = {}

    @property
    def stream_key(self) -> str:
        return self._stream_key

    @property
    def dlq_stream_key(self) -> str:
        return self._dlq_stream_key

    def submit(self, task: MemoryTask) -> None:
        """丢巩固事件到 Stream（非阻塞；Stream 常驻即持久）。"""
        payload = {
            "thread_id": task.thread_id,
            "turn_count": str(task.turn_count),
            # user_id（E2E 缺陷 C）：归属随事件持久化，消费端重建 MemoryTask
            # 时还原——Stream 路径不丢用户隔离
            "user_id": task.user_id or "",
            "messages": json.dumps(
                _messages_to_json(task.messages), ensure_ascii=False
            ),
        }
        self._client.xadd(self._stream_key, payload)

    def reclaim_pending(
        self,
        consumer: str,
        *,
        group: str = GROUP_NAME,
        min_idle_ms: int = CLAIM_MIN_IDLE_MS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        count: int = 10,
        audit_callback: Callable[[dict[str, Any]], None] | None = None,
    ) -> list[tuple[str, dict[str, str]]]:
        """认领指定消费者组中超期未 ACK 的遗留消息（超重试上限自动审计并 ACK）。"""
        reclaimed = _reclaim_pending_entries(
            self._client,
            stream_key=self._stream_key,
            dlq_stream_key=self._dlq_stream_key,
            group=group,
            consumer=consumer,
            min_idle_ms=min_idle_ms,
            max_retries=max_retries,
            count=count,
            audit_callback=audit_callback,
            fallback_deliveries=self._fallback_deliveries,
        )
        return [(eid, fields) for eid, fields, _deliveries in reclaimed]

    def failed_audit_entries(self, count: int = 100) -> list[tuple[str, dict[str, str]]]:
        """读取失败审计流（DLQ）中的记录。"""
        if not hasattr(self._client, "xrange"):
            return []
        rows = self._client.xrange(self._dlq_stream_key, count=count)
        return [(_text(eid), _decode_fields(fields)) for eid, fields in (rows or [])]


# 兼容别名（design.md 中引用的 RedisStreamQueue 名称）
RedisStreamQueue = StreamConsolidationQueue


class StreamConsolidationConsumer:
    """消费者侧：巩固 worker 进程持有。

    XREADGROUP 消费组读 + 处理 + XACK；
    启动时/每轮巡检通过 `reclaim_pending()` 认领孤儿 pending（崩溃残留重放），
    超过 `max_retries` 的毒丸消息写入失败审计（DLQ）并 ACK，防止阻塞队列。
    """

    def __init__(
        self,
        client: Any,
        handler: Callable[[MemoryTask], None],
        *,
        consumer_name: str,
        group: str = GROUP_NAME,
        batch: int = 10,
        block_ms: int = 5_000,
        claim_min_idle_ms: int = CLAIM_MIN_IDLE_MS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        stream_key: str = STREAM_KEY,
        dlq_stream_key: str | None = None,
        audit_callback: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._client = client
        self._handler = handler
        self._consumer = consumer_name
        self._group = group
        self._batch = batch
        self._block_ms = block_ms
        self._claim_min_idle_ms = claim_min_idle_ms
        self._max_retries = max_retries
        self._stream_key = stream_key
        self._dlq_stream_key = dlq_stream_key or f"{stream_key}:dlq"
        self._audit_callback = audit_callback
        self._fallback_deliveries: dict[str, int] = {}
        self._running = False
        self._ensure_group()

    @property
    def stream_key(self) -> str:
        return self._stream_key

    @property
    def dlq_stream_key(self) -> str:
        return self._dlq_stream_key

    # ---- lifecycle ----

    def _ensure_group(self) -> None:
        """幂等建组（BUSYGROUP = 已存在，跳过）。

        组的 last-delivered-id 即断线续传的偏移量——组在 Redis 侧常驻，
        消费者重启后 '>' 只取组未投递的新消息。
        """
        try:
            self._client.xgroup_create(
                self._stream_key, self._group, id="0", mkstream=True
            )
        except Exception as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    def run_forever(self) -> None:
        """消费主循环（阻塞；独立进程入口调）。Ctrl-C/stop() 退出。"""
        import signal

        self._running = True

        def _graceful(signum, frame):
            self.stop()

        try:
            signal.signal(signal.SIGINT, _graceful)
            signal.signal(signal.SIGTERM, _graceful)
        except (ValueError, OSError):
            pass  # 非主线程 / Windows 无 SIGTERM：仅靠 stop()

        # 启动即先执行一次崩溃遗留消息认领恢复
        try:
            reclaimed = self.reclaim_pending()
            if reclaimed:
                logger.info(
                    "stream consumer %s recovered %d pending entries on startup",
                    self._consumer,
                    reclaimed,
                )
        except Exception:
            logger.exception("startup pending recovery failed")

        while self._running:
            try:
                self.consume_once()
            except Exception:
                logger.exception("stream consumer loop error")
                time.sleep(1.0)

    def stop(self) -> None:
        self._running = False

    # ---- core semantics ----

    def consume_once(self) -> int:
        """单轮：认领孤儿 pending + 读新消息 + 处理 + ack。返处理数。"""
        processed = self.reclaim_pending()
        processed += self._read_new()
        return processed

    def reclaim_pending(
        self,
        consumer: str | None = None,
        *,
        min_idle_ms: int | None = None,
        max_retries: int | None = None,
    ) -> int:
        """认领崩溃消费者遗留的未 ACK 消息并处理；超重试上限转入失败审计并 ACK。

        Args:
            consumer: 认领归属消费者名，默认使用当前实例 `self._consumer`。
            min_idle_ms: 最小空闲毫秒阈值（防止抢占正在处理中的消息）。
            max_retries: 初始投递外的最大重试次数，超过则写入失败审计并 ACK。

        Returns:
            本轮成功处理并 ACK 的消息条数。
        """
        target_consumer = consumer or self._consumer
        idle_ms = self._claim_min_idle_ms if min_idle_ms is None else min_idle_ms
        retry_limit = self._max_retries if max_retries is None else max_retries

        reclaimed = _reclaim_pending_entries(
            self._client,
            stream_key=self._stream_key,
            dlq_stream_key=self._dlq_stream_key,
            group=self._group,
            consumer=target_consumer,
            min_idle_ms=idle_ms,
            max_retries=retry_limit,
            count=self._batch,
            audit_callback=self._audit_callback,
            fallback_deliveries=self._fallback_deliveries,
        )
        processed = 0
        for entry_id, fields, delivery_count in reclaimed:
            if self._process_and_ack(
                entry_id,
                fields,
                delivery_count=delivery_count,
                max_retries=retry_limit,
                consumer=target_consumer,
            ):
                processed += 1
        return processed

    def _reclaim_orphans(self) -> int:
        """向后兼容包装：委托给 `reclaim_pending()`。"""
        return self.reclaim_pending()

    def _read_new(self) -> int:
        """XREADGROUP '>' 读新消息（组偏移量推进）→ 处理 → ack。"""
        try:
            replies = self._client.xreadgroup(
                self._group,
                self._consumer,
                {self._stream_key: ">"},
                count=self._batch,
                block=self._block_ms,
            )
        except Exception as exc:
            # 阻塞读的客户端超时 = 该窗口内没有消息（redis-py 的读超时不继承
            # 服务端 BLOCK 的 nil 语义，socket 超时可能先于 BLOCK 到期触发）。
            # 这不是错误：返回 0，主循环下一轮继续读。
            if type(exc).__name__ == "TimeoutError" or "timeout" in str(exc).lower():
                return 0
            raise
        if not replies:
            return 0
        processed = 0
        for _stream, entries in replies:
            for entry_id, fields in entries:
                if self._process_and_ack(
                    _text(entry_id),
                    _decode_fields(fields),
                    delivery_count=1,
                    max_retries=self._max_retries,
                    consumer=self._consumer,
                ):
                    processed += 1
        return processed

    def _process_and_ack(
        self,
        entry_id: str,
        fields: dict[str, str],
        *,
        delivery_count: int = 1,
        max_retries: int | None = None,
        consumer: str | None = None,
    ) -> bool:
        """单条：反序列化 → handler 处理 → 成功 ack；失败留 PEL 或超重试上限审计+ACK。"""
        active_consumer = consumer or self._consumer
        retry_limit = self._max_retries if max_retries is None else max_retries

        try:
            task = MemoryTask(
                thread_id=fields["thread_id"],
                messages=_messages_from_json(json.loads(fields["messages"])),
                turn_count=int(fields.get("turn_count", "0")),
                # user_id：空串还原为 None（旧事件/无归属兼容 default 分区）
                user_id=fields.get("user_id") or None,
            )
        except Exception as exc:  # noqa: BLE001
            # 载荷损坏：无法处理的消息记入失败审计并 ack（毒丸防护），避免永久重放
            _record_failed_audit(
                self._client,
                stream_key=self._stream_key,
                dlq_stream_key=self._dlq_stream_key,
                group=self._group,
                consumer=active_consumer,
                entry_id=entry_id,
                fields=fields,
                times_delivered=delivery_count,
                reason="unparsable_payload",
                error=exc,
                audit_callback=self._audit_callback,
            )
            return False

        try:
            self._handler(task)
        except Exception as exc:
            if delivery_count > retry_limit:
                _record_failed_audit(
                    self._client,
                    stream_key=self._stream_key,
                    dlq_stream_key=self._dlq_stream_key,
                    group=self._group,
                    consumer=active_consumer,
                    entry_id=entry_id,
                    fields=fields,
                    times_delivered=delivery_count,
                    reason="max_retries_exceeded",
                    error=exc,
                    audit_callback=self._audit_callback,
                )
            else:
                logger.exception(
                    "stream entry %s handler failed (delivery %d/%d, stays pending for replay)",
                    entry_id,
                    delivery_count,
                    retry_limit + 1,
                )
            return False

        self._client.xack(self._stream_key, self._group, entry_id)
        self._fallback_deliveries.pop(entry_id, None)
        return True

    # ---- observability ----

    def pending_count(self) -> int:
        """PEL 大小（监控/测试用）。"""
        return int(self._client.xpending(self._stream_key, self._group)["pending"])

    def pending_entries(self) -> list:
        """PEL 明细（重放调试用）。"""
        return self._client.xpending_range(
            self._stream_key, self._group, min="-", max="+", count=100
        )

    def failed_audit_entries(self, count: int = 100) -> list[tuple[str, dict[str, str]]]:
        """失败审计流（DLQ）明细（监控/测试用）。"""
        if not hasattr(self._client, "xrange"):
            return []
        rows = self._client.xrange(self._dlq_stream_key, count=count)
        return [(_text(eid), _decode_fields(fields)) for eid, fields in (rows or [])]
