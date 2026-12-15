"""PG 持久 checkpointer — AsyncPostgresSaver + 连接池工厂。

统一读取 ``ENGRAM_PG_DSN``：
- 网关 lifespan 异步建 ``AsyncPostgresSaver``（幂等建表），预装进 checkpointer 单例槽位，
  bootstrap 里的 ``make_lead_agent`` 拿到的就是它；
- 进程重启后同一 DSN 读回同一会话状态；多 uvicorn worker 各持独立池、
  共享同一 PG 会话表——水平扩展从架构上成立。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from langgraph.types import Checkpointer

from engram.backend.agents.runtime.pg_pool import (
    PG_DSN_ENV,
    _POOL_CLOSE_TIMEOUT,
    _resolve_pool_timeouts,
    pg_dsn_from_env as pg_dsn_from_env,
    require_pg_dsn,
)

__all__ = [
    "PG_DSN_ENV",
    "close_pg_checkpointer",
    "create_pg_checkpointer",
    "pg_dsn_from_env",
]

if TYPE_CHECKING:
    from psycopg import AsyncConnection
    from psycopg_pool import AsyncConnectionPool

_ENV_KEYS = (PG_DSN_ENV,)


async def _close_async_pool_quietly(pool: Any) -> None:
    """Best-effort fast async pool close (tolerates test doubles without timeout kwarg)."""
    try:
        await pool.close(timeout=_POOL_CLOSE_TIMEOUT)
    except TypeError:
        try:
            await pool.close()
        except Exception:
            pass
    except Exception:
        pass


async def create_pg_checkpointer(
    dsn: str | None = None,
    *,
    connect_timeout: float | None = None,
) -> Checkpointer:
    """建 AsyncPostgresSaver（独立连接池 + 建表）。必须在事件循环内调用。

    pool 参数照抄官方 AsyncConnection.connect 形态：
    autocommit + dict_row（BasePostgresSaver 的 Conn 协议要求）。

    E2E 缺陷 A 兜底：win32 + Proactor 循环在建池之前秒级失败（可操作
    提示），而不是等 psycopg 拒绝后 30 秒 PoolTimeout。推荐入口
    python -m engram.backend.app.gateway 已保证 Selector 策略。
    """
    # 放在建池之前——快速失败不占连接资源；真实驱动路径必经此处
    # （lifespan / 独立调用方），fake saver 的测试 monkeypatch 本函数即可绕过。
    from engram.backend.agents.runtime.event_loop import assert_loop_compatible_for_pg

    assert_loop_compatible_for_pg()

    import psycopg
    from psycopg_pool import AsyncConnectionPool, PoolTimeout

    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

    effective = require_pg_dsn(dsn)
    open_timeout, conn_kwargs = _resolve_pool_timeouts(effective, connect_timeout)
    conn_kwargs["autocommit"] = True
    conn_kwargs["row_factory"] = _dict_row()

    # E2E 缺陷 I（前向兼容）：checkpoint 里冻结的 Engram 状态 dataclass
    # （AgentError 等）默认按"未注册类型"反序列化——LangGraph 未来严格
    # 模式会直接拦截。显式允许 engram.backend.agents.state.types 模块内
    # 定义的全部状态类（类形式 = (dotted_module, ClassName) 键，随重构
    # 自校验；只放开明确状态模块，不放开任意模块）。
    # 注意：必须走构造器 allowed_msgpack_modules——with_msgpack_allowlist()
    # 在默认 permissive 基座（True）上是 no-op（返回原实例不合并）。
    serde = JsonPlusSerializer(allowed_msgpack_modules=_engram_state_types())

    # Windows note: psycopg async rejects ProactorEventLoop, and uvicorn 0.54
    # creates Proactor by default on win32 (E2E 缺陷 A). 兼容启动走
    # `python -m engram.backend.app.gateway`（entry.py 强制 Selector 策略）；
    # assert_loop_compatible_for_pg() 在这里之前快速失败。
    pool = cast(
        "AsyncConnectionPool[AsyncConnection[dict[str, Any]]]",
        AsyncConnectionPool(
            conninfo=effective,
            min_size=1,
            max_size=5,
            open=False,
            timeout=open_timeout,
            kwargs=conn_kwargs,
        ),
    )
    try:
        await pool.open(wait=True, timeout=open_timeout)
        saver = AsyncPostgresSaver(pool, serde=serde)
        await saver.setup()  # 幂等建表（checkpoints / checkpoint_writes / …）
    except BaseException as exc:
        await _close_async_pool_quietly(pool)
        if isinstance(exc, (PoolTimeout, psycopg.OperationalError)):
            raise RuntimeError(
                f"Failed to connect to PostgreSQL ({PG_DSN_ENV}): {exc}. "
                "Start Postgres with `docker compose up -d postgres` or verify "
                f"{PG_DSN_ENV}."
            ) from exc
        raise
    return saver


async def close_pg_checkpointer(saver: Checkpointer) -> None:
    """关 saver 背后的连接池（lifespan shutdown 调；非 PG saver 忽略）。"""
    pool = getattr(saver, "conn", None)
    # AsyncPostgresSaver.conn 即构造时传入的 pool；只认 AsyncConnectionPool
    from psycopg_pool import AsyncConnectionPool

    if isinstance(pool, AsyncConnectionPool):
        await pool.close()


def _dict_row():
    from psycopg.rows import dict_row

    return dict_row


def _engram_state_types() -> list[type]:
    """checkpoint 允许清单：会进 ThreadState 的 Engram dataclass 模块。

    review medium：不止 state.types——multiagent.types 的 ArtifactRef 等也
    被冻结进 checkpoint（orchestration.specialist_artifacts），漏掉它们
    就还是"未注册类型"告警/严格模式降级。
    """
    import engram.backend.agents.multiagent.types as multiagent_types_mod
    import engram.backend.agents.state.types as state_types_mod

    types: list[type] = []
    for module in (state_types_mod, multiagent_types_mod):
        types.extend(
            cls for cls in vars(module).values()
            if isinstance(cls, type) and cls.__module__ == module.__name__
        )
    return types
