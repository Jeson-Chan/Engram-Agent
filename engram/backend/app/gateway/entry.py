"""网关启动入口 — Windows 兼容事件循环 + 启动自检快速失败。

E2E 缺陷 A（docs/e2e-baseline.md）：uvicorn 0.54 在 win32 默认创建
ProactorEventLoop，psycopg 异步驱动拒绝该循环，配置 PG DSN 的网关
启动阶段 PoolTimeout 失败。README 旧的 `uvicorn engram...main:app`
直接启动方式在 Windows + PG 下不可用。

修复（runtime-hardening / Windows 与 Postgres 启动）：
- 推荐入口 `python -m engram.backend.app.gateway`：win32 显式设置
  WindowsSelectorEventLoopPolicy，再 `uvicorn.run(app, loop="none")`
  （用当前策略创建的循环，不再让 uvicorn 自选 Proactor）。
- 兜底自检 `assert_loop_compatible_for_pg()`：即使调用方用裸 uvicorn
  启动，lifespan 在建 PG checkpointer 之前检查运行中的循环——不兼容
  立即抛 RuntimeError（秒级失败 + 可操作提示），而不是等 30 秒
  PoolTimeout。
"""

from __future__ import annotations

from engram.backend.agents.runtime.event_loop import (
    _LOOP_HINT,
    IncompatibleLoopError,
    _is_proactor_loop,
    assert_loop_compatible_for_pg,
    ensure_compatible_loop_policy,
)

__all__ = [
    "IncompatibleLoopError",
    "ensure_compatible_loop_policy",
    "assert_loop_compatible_for_pg",
    "run_gateway",
    "_is_proactor_loop",
    "_LOOP_HINT",
]


def run_gateway(
    host: str | None = None,
    port: int | None = None,
    log_level: str = "info",
) -> None:
    """推荐启动入口（README / Compose 命令）：同一配置源绑定地址 + Selector 兼容循环 + 优雅停机钩子。"""
    import os

    ensure_compatible_loop_policy()
    import uvicorn

    from engram.backend.app.gateway.auth import generate_auth_token, is_loopback_host
    from engram.backend.app.gateway.main import create_app

    effective_host = (host or os.environ.get("ENGRAM_GATEWAY_HOST") or "127.0.0.1").strip()
    effective_port = (
        int(port)
        if port is not None
        else int(os.environ.get("ENGRAM_GATEWAY_PORT", "").strip() or "8000")
    )
    os.environ["ENGRAM_GATEWAY_HOST"] = effective_host

    token = os.environ.get("ENGRAM_GATEWAY_AUTH_TOKEN", "").strip()
    if is_loopback_host(effective_host) and not token:
        # 本机回环手动启动且未设环境变量时自动生成 256-bit 随机 Token
        token = generate_auth_token()
        os.environ["ENGRAM_GATEWAY_AUTH_TOKEN"] = token

    instance_id = os.environ.get("ENGRAM_GATEWAY_INSTANCE_ID", "").strip() or None
    gateway_app = create_app(
        bind_host=effective_host,
        auth_token=token or None,
        instance_id=instance_id,
    )

    config = uvicorn.Config(
        gateway_app,
        host=effective_host,
        port=effective_port,
        loop="none",
        log_level=log_level,
    )
    server = uvicorn.Server(config)

    def _trigger_shutdown() -> None:
        server.should_exit = True

    gateway_app.state.shutdown_callback = _trigger_shutdown
    server.run()


if __name__ == "__main__":  # pragma: no cover
    run_gateway()
