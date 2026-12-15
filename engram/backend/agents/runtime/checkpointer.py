"""Checkpointer 工厂 — LangGraph graph 状态持久化单例。

默认进程内 InMemorySaver 仅供无数据库单测使用；生产路径统一使用
``AsyncPostgresSaver``（读取 ``ENGRAM_PG_DSN``），由网关 lifespan 异步建表并
通过 ``set_checkpointer()`` 预装进单例槽位。
"""

from __future__ import annotations

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Checkpointer

_cp: Checkpointer | None = None


def get_checkpointer() -> Checkpointer:
    """返回全局 checkpointer 单例（预装的 PG saver 或单测用 InMemorySaver）。"""
    global _cp
    if _cp is None:
        _cp = InMemorySaver()
    return _cp


def set_checkpointer(saver: Checkpointer) -> None:
    """预装持久 saver（PG）或测试 saver 进单例槽位——须在首次 get_checkpointer() 前。"""
    global _cp
    _cp = saver


def reset_checkpointer() -> None:
    """重置单例，强制下次 get_checkpointer() 创建新实例。测试用。"""
    global _cp
    _cp = None


async def create_checkpointer(pg_dsn: str | None = None) -> Checkpointer:
    """统一 Checkpointer 工厂：强制使用 ``AsyncPostgresSaver``（未配或不可达直接报错）。"""
    from engram.backend.agents.runtime.pg_checkpointer import create_pg_checkpointer
    from engram.backend.agents.runtime.pg_pool import require_pg_dsn

    return await create_pg_checkpointer(require_pg_dsn(pg_dsn))


async def close_checkpointer(saver: Checkpointer) -> None:
    """关闭持久 PostgreSQL Checkpointer 连接池。"""
    from engram.backend.agents.runtime.pg_checkpointer import close_pg_checkpointer

    await close_pg_checkpointer(saver)
