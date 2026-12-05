"""Gateway 闭合安全边界与鉴权中间件（Phase 1 原型安全基线）。

策略：
- 非回环监听地址（非 127.0.0.1 / ::1 / localhost）：强制启用全局鉴权拦截，除
  `GET /health` 外所有端点必须携带匹配 `ENGRAM_GATEWAY_AUTH_TOKEN` 的
  `Authorization: Bearer <token>`；未配置 Token 时维持 Fail-closed，一律返回 401。
- 回环监听地址（127.0.0.1 / ::1 / localhost）：配置了 Token（生产入口 `run_gateway`
  与 `GatewaySupervisor` 均强制生成 256-bit 随机 Token）时同样校验 Bearer Token。
- `/health` 公开返回非敏感就绪摘要与 `instance_id`（绝不泄漏密钥、DSN 或 Token）。
"""

from __future__ import annotations

import hmac
import os
import secrets
import sys
from dataclasses import dataclass
from pathlib import Path

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})
_TEST_CLIENT_HOSTS = frozenset({"testclient", "testserver"})
_PUBLIC_PATHS = frozenset({"/health"})


def is_loopback_host(host: str | None) -> bool:
    """判断监听地址是否为本机回环地址。"""
    normalized = (host or "").strip().lower()
    return normalized in _LOOPBACK_HOSTS


def _infer_host_from_argv(argv: list[str] | None = None) -> str | None:
    """从进程命令行参数提取 `--host`（兜底裸 `uvicorn --host 0.0.0.0` 启动）。"""
    args = list(sys.argv[1:] if argv is None else argv)
    for idx, arg in enumerate(args):
        if arg == "--host" and idx + 1 < len(args):
            return args[idx + 1].strip() or None
        if arg.startswith("--host="):
            return arg.split("=", 1)[1].strip() or None
    return None


def _is_container_env() -> bool:
    """检测是否运行在容器内（容器内默认需视作非回环边界，Fail-closed）。"""
    if os.environ.get("ENGRAM_DOCKER", "").strip().lower() in ("1", "true", "yes"):
        return True
    return Path("/.dockerenv").exists()


def generate_auth_token() -> str:
    """生成 256-bit URL-safe 随机 Bearer Token。"""
    return secrets.token_urlsafe(32)


@dataclass(frozen=True)
class GatewayAuthConfig:
    bind_host: str
    auth_token: str | None
    is_loopback: bool

    @property
    def auth_required(self) -> bool:
        """非回环一律强制鉴权（含 fail-closed）；回环在配置了 token 时强制校验。"""
        if not self.is_loopback:
            return True
        return bool(self.auth_token)


def resolve_auth_config(
    *,
    bind_host: str | None = None,
    auth_token: str | None = None,
    argv: list[str] | None = None,
) -> GatewayAuthConfig:
    if bind_host is not None:
        host = bind_host.strip() or "127.0.0.1"
    else:
        env_host = os.environ.get("ENGRAM_GATEWAY_HOST", "").strip()
        argv_host = _infer_host_from_argv(argv)
        if env_host:
            host = env_host
        elif argv_host:
            host = argv_host
        elif _is_container_env():
            host = "0.0.0.0"
        else:
            host = "127.0.0.1"

    raw_token = (
        auth_token
        if auth_token is not None
        else os.environ.get("ENGRAM_GATEWAY_AUTH_TOKEN", "")
    )
    token = raw_token.strip() or None
    return GatewayAuthConfig(
        bind_host=host,
        auth_token=token,
        is_loopback=is_loopback_host(host),
    )


def _extract_bearer_token(header_value: str | None) -> str | None:
    if not header_value:
        return None
    parts = header_value.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


def _request_requires_non_loopback_auth(request: Request) -> bool:
    """运行时 ASGI scope 纵深防御：实际监听地址或客户端来源为非回环时强制鉴权。"""
    server = request.scope.get("server")
    if isinstance(server, (tuple, list)) and server:
        server_host = str(server[0] or "").strip().lower()
        if (
            server_host
            and not is_loopback_host(server_host)
            and server_host not in _TEST_CLIENT_HOSTS
        ):
            return True
    client = request.client
    if client is not None and client.host:
        client_host = str(client.host).strip().lower()
        if (
            client_host
            and not is_loopback_host(client_host)
            and client_host not in _TEST_CLIENT_HOSTS
        ):
            return True
    return False


class GatewayAuthMiddleware(BaseHTTPMiddleware):
    """闭合安全边界中间件：校验 Bearer Token，公开路径仅放行 GET /health。"""

    def __init__(self, app, auth_config: GatewayAuthConfig) -> None:
        super().__init__(app)
        self._auth_config = auth_config

    async def dispatch(self, request: Request, call_next):
        if request.method == "GET" and request.url.path in _PUBLIC_PATHS:
            return await call_next(request)

        cfg = self._auth_config
        runtime_non_loopback = _request_requires_non_loopback_auth(request)
        if not cfg.auth_required and not runtime_non_loopback:
            return await call_next(request)

        # 非回环且未配置 token → Fail-closed 401
        if not cfg.auth_token:
            return JSONResponse(
                status_code=401,
                content={
                    "detail": "authentication required for non-loopback gateway",
                    "code": "unauthorized",
                },
                headers={"WWW-Authenticate": "Bearer"},
            )

        presented = _extract_bearer_token(request.headers.get("authorization"))
        if not presented or not hmac.compare_digest(presented, cfg.auth_token):
            return JSONResponse(
                status_code=401,
                content={
                    "detail": "invalid or missing bearer token",
                    "code": "unauthorized",
                },
                headers={"WWW-Authenticate": "Bearer"},
            )

        return await call_next(request)
