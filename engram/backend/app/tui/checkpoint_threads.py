"""checkpointer thread 列表 — 网关离线时会话切换器的回退数据源。

fix-tui-smoke-issues 方案 A：主路网关注册表（gateway.db），离线回退
checkpointer 里实际有状态的 thread。alist 返回 checkpoint 元组序列
（按时间倒序），distinct thread_id 保序去重——最近活跃的 thread 排前。
同步包装：SessionSwitcher 的 worker 线程里跑（不在事件循环内）。
"""
from __future__ import annotations

import asyncio
from typing import Any


def list_thread_ids(checkpointer: Any, limit: int = 30) -> list[str]:
    """distinct thread_id 列表（最近优先）；无状态/异常由调用方兜底。"""
    seen: list[str] = []
    for config in _alist_sync(checkpointer):
        tid = (config.get("configurable") or {}).get("thread_id")
        if tid and tid not in seen:
            seen.append(str(tid))
            if len(seen) >= limit:
                break
    return seen


def _alist_sync(checkpointer: Any) -> list[dict]:
    """同步拉取 checkpoint 配置列表（兼容 sync/async 两种 checkpointer）。"""
    aget = getattr(checkpointer, "alist", None)
    get = getattr(checkpointer, "list", None)
    if callable(aget):
        return asyncio.run(_collect(aget))
    if callable(get):
        return list(get(None))
    return []


async def _collect(aget: Any) -> list[dict]:
    out: list[dict] = []
    async for config in aget(None):
        out.append(dict(config))
    return out
