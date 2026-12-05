"""巩固 worker 独立进程入口 — Redis Stream 消费者（issue 08 + Phase 3C 恢复加固）。

独立于 Web 进程运行：Web 重启不打断巩固（Stream 事件持久在 Redis，
事件不丢；worker 重启后自动调用 `reclaim_pending()` 认领孤儿未 ACK 消息重放，
超过最大重试次数的毒丸转入失败审计流并 ACK，再从消费者组偏移量继续消费）。

用法（仓库根，需 ENGRAM_REDIS_URL + 记忆配置）：
    python -m engram.backend.agents.memory.consolidation_worker

可选环境变量：
    ENGRAM_CONSOLIDATION_CLAIM_MIN_IDLE_MS（默认 30000）
    ENGRAM_CONSOLIDATION_MAX_RETRIES（默认 3）

无 Redis 配置时退出码 1 提示（本入口只在 Stream 模式有意义）。
"""

from __future__ import annotations

import logging
import os
import socket
import sys
from collections.abc import Callable
from typing import Any

from engram.backend.agents.memory.stream_queue import (
    CLAIM_MIN_IDLE_MS,
    DEFAULT_MAX_RETRIES,
    GROUP_NAME,
    STREAM_KEY,
    StreamConsolidationConsumer,
)

logging.basicConfig(
    level=os.environ.get("ENGRAM_LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger("engram.consolidation_worker")


def _consumer_name() -> str:
    """消费者名：host-pid（组内唯一即可；重启用新名避免 PEL 归属混乱，
    孤儿消息由 reclaim_pending 认领兜底）。"""
    return f"{socket.gethostname()}-{os.getpid()}"


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        logger.warning("invalid integer env %s=%r; using default %d", name, raw, default)
        return default


def build_consolidation_consumer(
    client: Any,
    handler: Callable[[Any], None],
    *,
    consumer_name: str | None = None,
    group: str = GROUP_NAME,
    stream_key: str = STREAM_KEY,
    claim_min_idle_ms: int | None = None,
    max_retries: int | None = None,
    audit_callback: Callable[[dict[str, Any]], None] | None = None,
) -> StreamConsolidationConsumer:
    """构建带崩溃认领恢复与毒丸审计策略的 StreamConsolidationConsumer。"""
    idle_ms = (
        _env_int("ENGRAM_CONSOLIDATION_CLAIM_MIN_IDLE_MS", CLAIM_MIN_IDLE_MS, minimum=0)
        if claim_min_idle_ms is None
        else claim_min_idle_ms
    )
    retries = (
        _env_int("ENGRAM_CONSOLIDATION_MAX_RETRIES", DEFAULT_MAX_RETRIES, minimum=0)
        if max_retries is None
        else max_retries
    )
    return StreamConsolidationConsumer(
        client,
        handler=handler,
        consumer_name=consumer_name or _consumer_name(),
        group=group,
        stream_key=stream_key,
        claim_min_idle_ms=idle_ms,
        max_retries=retries,
        audit_callback=audit_callback,
    )


def main() -> int:
    # 独立进程不经过 bootstrap_runtime——必须自行把 env 装载进
    # MemoryConfig 单例，否则 redis_url / storage_path 全是默认空值
    from engram.backend.agents.config.loader import load_config
    from engram.backend.agents.memory.config import get_memory_config, set_memory_config

    set_memory_config(load_config().memory)
    config = get_memory_config()
    if not config.redis_url:
        print(
            "consolidation worker requires ENGRAM_REDIS_URL "
            "(stream mode); in-process queue is used otherwise",
            file=sys.stderr,
        )
        return 1

    import redis

    from engram.backend.agents.memory.bootstrap import get_memory_provider

    provider = get_memory_provider()
    if provider is None:
        print("memory disabled (config.use empty); nothing to do", file=sys.stderr)
        return 0

    # LLM：复用 provider 侧已构造的 researcher model（无独立路由需求）
    from engram.backend.agents.config.model_router import ModelRouter

    llm = ModelRouter().build_model("researcher")

    from engram.backend.agents.memory.worker import MemoryWorker

    # 复用 MemoryWorker 的单任务处理逻辑（抽取 + consolidate），
    # 但不 start() 它的线程——只拿 _process 当 stream handler。
    processor = MemoryWorker(manager=provider.manager(), llm=llm)

    client = redis.Redis.from_url(
        config.redis_url, decode_responses=True, socket_connect_timeout=5
    )
    try:
        consumer = build_consolidation_consumer(
            client,
            handler=processor._process,
        )
        logger.info(
            "consolidation worker started (consumer=%s group=%s claim_min_idle_ms=%d max_retries=%d)",
            consumer._consumer,
            consumer._group,
            consumer._claim_min_idle_ms,
            consumer._max_retries,
        )
        # run_forever() 内部会在启动阶段自动执行 reclaim_pending() 恢复遗留未 ACK 任务
        consumer.run_forever()
        logger.info("consolidation worker stopped")
        return 0
    finally:
        try:
            client.close()
        except Exception:
            pass
        if hasattr(provider, "shutdown"):
            try:
                provider.shutdown()
            except Exception:
                pass


if __name__ == "__main__":
    sys.exit(main())
