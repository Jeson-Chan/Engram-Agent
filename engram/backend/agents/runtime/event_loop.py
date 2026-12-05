"""Asyncio 事件循环兼容性工具 — Windows Selector 策略与 PG 启动自检。

uvicorn 在 win32 默认创建 ProactorEventLoop，而 psycopg 异步驱动拒绝该循环，
配置 PG DSN 的网关若不提前切换或检测，会在启动阶段因 PoolTimeout 失败。

- ``ensure_compatible_loop_policy()``：进程启动阶段强制设置
  ``WindowsSelectorEventLoopPolicy``（非 win32 平台为 no-op）。
- ``assert_loop_compatible_for_pg()``：在创建 PG checkpointer 之前检测当前
  事件循环，若为 win32 + ProactorEventLoop 则立即抛出 ``IncompatibleLoopError``。
"""

from __future__ import annotations

import asyncio
import sys

_LOOP_HINT = (
    "psycopg async requires SelectorEventLoop on Windows. "
    "Start the gateway with `python -m engram.backend.app.gateway` "
    "(it forces WindowsSelectorEventLoopPolicy), or set the policy "
    "yourself before creating the loop: "
    "asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())"
)


class IncompatibleLoopError(RuntimeError):
    """事件循环与异步 PG 驱动不兼容（Windows Proactor + psycopg）。"""


def ensure_compatible_loop_policy() -> None:
    """win32 → WindowsSelectorEventLoopPolicy；其它平台 no-op。

    必须在事件循环创建之前调用（进程启动阶段）。幂等。
    """
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


def _is_proactor_loop(loop: asyncio.AbstractEventLoop) -> bool:
    return type(loop).__name__ == "ProactorEventLoop"


def assert_loop_compatible_for_pg(
    loop: asyncio.AbstractEventLoop | None = None,
    platform: str | None = None,
) -> None:
    """启动自检：win32 + ProactorEventLoop + PG 场景快速失败。

    loop None → 取当前运行/默认循环；platform None → sys.platform。
    兼容（非 win32 / Selector 循环）→ 直接返回。
    """
    if loop is None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            policy = asyncio.get_event_loop_policy()
            if hasattr(policy, "get_event_loop"):
                try:
                    loop = policy.get_event_loop()
                except RuntimeError:
                    loop = None
            else:
                loop = None
    if loop is None:
        return
    plat = platform if platform is not None else sys.platform
    if plat == "win32" and _is_proactor_loop(loop):
        raise IncompatibleLoopError(
            f"event loop {type(loop).__name__} is incompatible with async "
            f"postgres drivers on win32. {_LOOP_HINT}"
        )
