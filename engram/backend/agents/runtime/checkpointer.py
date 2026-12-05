"""Checkpointer 工厂 — LangGraph graph 状态持久化单例。

借鉴 deer-flow runtime/checkpointer/provider.py。默认 InMemorySaver（进程内，
CLI / 测试）；PG 持久形态见 pg_checkpointer.py——网关 lifespan 在 DSN 配置时
先异步建 AsyncPostgresSaver 并 set_checkpointer() 预装，这里 get_checkpointer()
就返回它（进程内单例退役，持久化生效）。

checkpointer 是 create_agent(checkpointer=...) 编译参数，LangGraph 内部处理持久化，
无 hook。thread_id 在 config.configurable 透传，自动按 thread 存取 state。
"""

from __future__ import annotations

from pathlib import Path

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Checkpointer

_cp: Checkpointer | None = None


def get_checkpointer() -> Checkpointer:
    """返回全局 checkpointer 单例（预装的 PG/SQLite saver 或 InMemorySaver）。

    网关路径：lifespan 已 set_checkpointer(AsyncPostgresSaver | AsyncSqliteSaver) 时直接返回它。
    未预装（本地单测）→ 首次调用创建 InMemorySaver。模式切换重建
    graph 时复用同一单例 + 同一 thread_id，state 跨模式累积保留。
    """
    global _cp
    if _cp is None:
        _cp = InMemorySaver()
    return _cp


def set_checkpointer(saver: Checkpointer) -> None:
    """预装持久 saver（PG / SQLite）进单例槽位——须在首次 get_checkpointer() 前。"""
    global _cp
    _cp = saver


def reset_checkpointer() -> None:
    """重置单例，强制下次 get_checkpointer() 创建新实例。测试用。"""
    global _cp
    _cp = None


async def create_checkpointer(
    pg_dsn: str | None = None,
    sqlite_path: str | Path | None = None,
) -> Checkpointer:
    """统一 Checkpointer 工厂：

    - 显式配置 PG DSN（参数或环境变量）→ `AsyncPostgresSaver`；不可达直接报错，绝不静默降级。
    - 未配置 PG DSN → 本地 `AsyncSqliteSaver`（默认 `.engram/checkpoints.db`）。
    """
    from engram.backend.agents.runtime.pg_checkpointer import (
        create_pg_checkpointer,
        pg_dsn_from_env,
    )
    from engram.backend.agents.runtime.sqlite_checkpointer import (
        create_sqlite_checkpointer,
    )

    effective_dsn = (pg_dsn or pg_dsn_from_env() or "").strip()
    if effective_dsn:
        return await create_pg_checkpointer(effective_dsn)
    return await create_sqlite_checkpointer(sqlite_path)


async def close_checkpointer(saver: Checkpointer) -> None:
    """关闭任意持久 Checkpointer（PG 连接池或 SQLite 连接）。"""
    from engram.backend.agents.runtime.pg_checkpointer import close_pg_checkpointer
    from engram.backend.agents.runtime.sqlite_checkpointer import (
        close_sqlite_checkpointer,
    )

    await close_pg_checkpointer(saver)
    await close_sqlite_checkpointer(saver)
