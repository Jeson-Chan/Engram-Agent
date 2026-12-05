"""Gateway MCP 管理端点 — 受全局 Bearer 鉴权与 Phase 3B 脱敏/并发锁保护。

端点：
- GET    /mcp/servers         — 列出已配置 MCP server 状态与已加载 MCP 工具总数（脱敏）
- POST   /mcp/servers         — 运行时添加 MCP server、脱敏落盘并重载工具图
- DELETE /mcp/servers/{name}  — 移除 MCP server、持久化并重载工具图
- POST   /mcp/reload          — 在并发写锁下刷新 MCP 工具并重建 LeaderAgent 图
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from typing import Any, Literal

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from engram.backend.agents.mcp.config import McpServerConfig
from engram.backend.agents.mcp.guards.credential_sanitizer import CredentialSanitizer

logger = logging.getLogger(__name__)


class McpServerAddRequest(BaseModel):
    """POST /mcp/servers 请求体。"""

    name: str = Field(min_length=1, max_length=128)
    transport: Literal["stdio", "http", "sse"] = "stdio"
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    enabled: bool = True
    timeout: int = Field(default=300, gt=0, le=3600)
    connect_timeout: int = Field(default=60, gt=0, le=600)
    include_tools: list[str] = Field(default_factory=list)
    exclude_tools: list[str] = Field(default_factory=list)


def _get_mutation_lock(app: FastAPI) -> asyncio.Lock:
    lock = getattr(app.state, "runtime_mutation_lock", None)
    if not isinstance(lock, asyncio.Lock):
        lock = asyncio.Lock()
        app.state.runtime_mutation_lock = lock
    return lock


def _count_mcp_tools(runtime: Any) -> int:
    try:
        from engram.backend.agents.agent_tools.mcp_metadata import count_mcp_tools

        return int(count_mcp_tools(runtime))
    except Exception as exc:
        logger.debug("count_mcp_tools failed: %s", type(exc).__name__)
        return 0


def _sanitize_server_items(
    servers: list[dict[str, Any]],
    sanitizer: CredentialSanitizer,
) -> list[dict[str, Any]]:
    cleaned: list[dict[str, Any]] = []
    for item in servers:
        row: dict[str, Any] = {
            "name": str(item.get("name", "")),
            "transport": str(item.get("transport", "")),
            "tool_count": int(item.get("tool_count", 0) or 0),
            "health_state": str(item.get("health_state", "unknown")),
        }
        if item.get("error"):
            row["error"] = sanitizer.sanitize_text(str(item["error"]))
        cleaned.append(row)
    return cleaned


def _get_sanitizer(mgr: Any) -> CredentialSanitizer:
    loader = getattr(mgr, "_loader", None)
    sanitizer = getattr(loader, "sanitizer", None)
    if isinstance(sanitizer, CredentialSanitizer):
        return sanitizer
    return CredentialSanitizer()


async def _reload_runtime_mcp(app: FastAPI) -> Any:
    """在主循环已刷新 McpManager 后重建 LeaderAgent 图，绝不跨事件循环二次 refresh。"""
    runtime = getattr(app.state, "runtime", None)
    if runtime is not None and hasattr(runtime, "reload_mcp_tools"):
        sig = inspect.signature(runtime.reload_mcp_tools)
        if "refresh" in sig.parameters:
            new_runtime = await asyncio.to_thread(runtime.reload_mcp_tools, refresh=False)
        else:
            new_runtime = await asyncio.to_thread(runtime.reload_mcp_tools)
        app.state.runtime = new_runtime
        return new_runtime
    return runtime


def mount_mcp_routes(app: FastAPI) -> None:
    """挂载 MCP 受控管理路由。"""

    @app.get("/mcp/servers")
    async def list_mcp_servers() -> dict[str, Any]:
        runtime = getattr(app.state, "runtime", None)
        if runtime is None:
            raise HTTPException(status_code=503, detail="agent runtime not ready")
        mgr = getattr(runtime, "mcp_manager", None)
        if mgr is None:
            return {"enabled": False, "servers": [], "mcp_tool_count": 0}
        sanitizer = _get_sanitizer(mgr)
        servers = _sanitize_server_items(list(mgr.list_servers()), sanitizer)
        return {
            "enabled": True,
            "servers": servers,
            "mcp_tool_count": _count_mcp_tools(runtime),
        }

    @app.post("/mcp/servers")
    async def add_mcp_server(payload: McpServerAddRequest) -> dict[str, Any]:
        runtime = getattr(app.state, "runtime", None)
        if runtime is None:
            raise HTTPException(status_code=503, detail="agent runtime not ready")
        mgr = getattr(runtime, "mcp_manager", None)
        if mgr is None:
            raise HTTPException(
                status_code=503,
                detail={"detail": "MCP module not enabled", "code": "service_unavailable"},
            )

        name = payload.name.strip()
        if not name:
            raise HTTPException(
                status_code=422,
                detail={"detail": "server name must not be empty", "code": "invalid_request"},
            )

        sanitizer = _get_sanitizer(mgr)
        sanitizer.register_mapping(payload.env)
        sanitizer.register_mapping(payload.headers)
        sanitizer.register_args(payload.args)

        if payload.transport == "stdio" and not (payload.command or "").strip():
            raise HTTPException(
                status_code=422,
                detail={"detail": "stdio transport requires command", "code": "invalid_request"},
            )
        if payload.transport in ("http", "sse") and not (payload.url or "").strip():
            raise HTTPException(
                status_code=422,
                detail={
                    "detail": f"{payload.transport} transport requires url",
                    "code": "invalid_request",
                },
            )

        server_cfg = McpServerConfig(
            name=name,
            transport=payload.transport,
            command=payload.command.strip() if payload.command else None,
            args=list(payload.args),
            env=dict(payload.env),
            url=payload.url.strip() if payload.url else None,
            headers=dict(payload.headers),
            enabled=payload.enabled,
            timeout=payload.timeout,
            connect_timeout=payload.connect_timeout,
            include_tools=list(payload.include_tools),
            exclude_tools=list(payload.exclude_tools),
        )

        lock = _get_mutation_lock(app)
        async with lock:
            try:
                ok = await mgr.add_server(server_cfg)
            except Exception as exc:
                safe_msg = sanitizer.sanitize_text(str(exc))
                logger.warning("POST /mcp/servers failed for %s: %s", name, safe_msg)
                raise HTTPException(
                    status_code=400,
                    detail={"detail": f"failed to add MCP server '{name}': {safe_msg}", "code": "invalid_request"},
                ) from exc

            if not ok:
                health_info = None
                loader = getattr(mgr, "_loader", None)
                if loader is not None and hasattr(loader, "get_server_health"):
                    health_info = loader.get_server_health(name)
                raw_reason = (
                    str(health_info.get("error"))
                    if isinstance(health_info, dict) and health_info.get("error")
                    else "connection or tool discovery failed"
                )
                safe_reason = sanitizer.sanitize_text(raw_reason)
                raise HTTPException(
                    status_code=502,
                    detail={
                        "detail": f"MCP server '{name}' failed to connect: {safe_reason}",
                        "code": "mcp_connect_failed",
                    },
                )

            try:
                updated_runtime = await _reload_runtime_mcp(app)
            except Exception as exc:
                safe_msg = sanitizer.sanitize_text(str(exc))
                logger.warning("MCP runtime reload after add failed for %s: %s", name, safe_msg)
                raise HTTPException(
                    status_code=503,
                    detail={"detail": f"MCP reload failed: {safe_msg}", "code": "service_unavailable"},
                ) from exc

            servers = _sanitize_server_items(list(mgr.list_servers()), sanitizer)
            added_entry = next((s for s in servers if s["name"] == name), None)
            return {
                "added": True,
                "server": added_entry,
                "servers": servers,
                "mcp_tool_count": _count_mcp_tools(updated_runtime),
            }

    @app.delete("/mcp/servers/{name}")
    async def delete_mcp_server(name: str) -> dict[str, Any]:
        runtime = getattr(app.state, "runtime", None)
        if runtime is None:
            raise HTTPException(status_code=503, detail="agent runtime not ready")
        mgr = getattr(runtime, "mcp_manager", None)
        if mgr is None:
            raise HTTPException(
                status_code=503,
                detail={"detail": "MCP module not enabled", "code": "service_unavailable"},
            )

        sanitizer = _get_sanitizer(mgr)
        lock = _get_mutation_lock(app)
        async with lock:
            if not hasattr(mgr, "remove_server"):
                raise HTTPException(
                    status_code=501,
                    detail={"detail": "MCP manager does not support removal", "code": "not_implemented"},
                )
            try:
                removed = await mgr.remove_server(name)
            except Exception as exc:
                safe_msg = sanitizer.sanitize_text(str(exc))
                logger.warning("DELETE /mcp/servers/%s failed: %s", name, safe_msg)
                raise HTTPException(
                    status_code=503,
                    detail={"detail": f"failed to remove MCP server '{name}': {safe_msg}", "code": "service_unavailable"},
                ) from exc
            if not removed:
                raise HTTPException(status_code=404, detail=f"MCP server not found: {name}")
            try:
                updated_runtime = await _reload_runtime_mcp(app)
            except Exception as exc:
                safe_msg = sanitizer.sanitize_text(str(exc))
                logger.warning("MCP runtime reload after delete failed for %s: %s", name, safe_msg)
                raise HTTPException(
                    status_code=503,
                    detail={"detail": f"MCP reload failed: {safe_msg}", "code": "service_unavailable"},
                ) from exc
            servers = _sanitize_server_items(list(mgr.list_servers()), sanitizer)
            return {
                "removed": True,
                "name": name,
                "servers": servers,
                "mcp_tool_count": _count_mcp_tools(updated_runtime),
            }

    @app.post("/mcp/reload")
    async def reload_mcp_servers() -> dict[str, Any]:
        runtime = getattr(app.state, "runtime", None)
        if runtime is None:
            raise HTTPException(status_code=503, detail="agent runtime not ready")
        mgr = getattr(runtime, "mcp_manager", None)
        if mgr is None:
            raise HTTPException(
                status_code=503,
                detail={"detail": "MCP module not enabled", "code": "service_unavailable"},
            )

        sanitizer = _get_sanitizer(mgr)
        lock = _get_mutation_lock(app)
        async with lock:
            try:
                if hasattr(mgr, "refresh"):
                    await mgr.refresh()
                updated_runtime = await _reload_runtime_mcp(app)
            except Exception as exc:
                safe_msg = sanitizer.sanitize_text(str(exc))
                logger.warning("POST /mcp/reload failed: %s", safe_msg)
                raise HTTPException(
                    status_code=503,
                    detail={"detail": f"MCP reload failed: {safe_msg}", "code": "service_unavailable"},
                ) from exc

            servers = _sanitize_server_items(list(mgr.list_servers()), sanitizer)
            return {
                "reloaded": True,
                "servers": servers,
                "mcp_tool_count": _count_mcp_tools(updated_runtime),
            }
