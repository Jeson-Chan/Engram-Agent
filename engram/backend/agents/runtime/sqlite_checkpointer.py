"""SQLite 持久 checkpointer — AsyncSqliteSaver 工厂（未配 PG 时的本地持久默认）。

遵循 Phase 1 单机 SQLite 约束：
- 默认落盘 `.engram/checkpoints.db`（可通过 `ENGRAM_CHECKPOINT_SQLITE_PATH` 覆盖）
- `PRAGMA busy_timeout=5000`
- `PRAGMA journal_mode=DELETE`（在 `saver.setup()` 之后强制设置，避免跨挂载 WAL shm 损坏）
- 与 `AsyncPostgresSaver` 共享同一份 `_engram_state_types()` msgpack 白名单
"""

from __future__ import annotations

import os
from pathlib import Path

from langgraph.types import Checkpointer

_PROJECT_ROOT = Path(__file__).resolve().parents[4]


def default_sqlite_checkpoint_path() -> Path:
    configured = os.environ.get("ENGRAM_CHECKPOINT_SQLITE_PATH", "").strip()
    if configured:
        return Path(configured)
    return _PROJECT_ROOT / ".engram" / "checkpoints.db"


async def create_sqlite_checkpointer(
    db_path: str | Path | None = None,
) -> Checkpointer:
    """建 AsyncSqliteSaver 并完成建表与 PRAGMA 配置。必须在事件循环内调用。"""
    import aiosqlite
    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

    from engram.backend.agents.runtime.pg_checkpointer import _engram_state_types

    if db_path is None:
        raw_path = str(default_sqlite_checkpoint_path())
    else:
        raw_path = str(db_path)

    if raw_path != ":memory:":
        Path(raw_path).parent.mkdir(parents=True, exist_ok=True)

    conn = await aiosqlite.connect(raw_path)
    try:
        await conn.execute("PRAGMA busy_timeout=5000")
        serde = JsonPlusSerializer(allowed_msgpack_modules=_engram_state_types())
        saver = AsyncSqliteSaver(conn, serde=serde)
        await saver.setup()
        # AsyncSqliteSaver.setup() 会切到 WAL；Phase 1 契约统一要求 DELETE 模式 + busy_timeout=5000
        await conn.execute("PRAGMA busy_timeout=5000")
        if raw_path != ":memory:":
            await conn.execute("PRAGMA journal_mode=DELETE")
        await conn.commit()
        return saver
    except Exception:
        await conn.close()
        raise


async def close_sqlite_checkpointer(saver: Checkpointer) -> None:
    """关闭 AsyncSqliteSaver 背后的 aiosqlite 连接；非 SQLite saver 忽略。"""
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

    if isinstance(saver, AsyncSqliteSaver):
        await saver.conn.close()
