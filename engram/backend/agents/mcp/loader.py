"""MCP 连接生命周期 — eager 并行加载 + 按需 refresh + 安全层应用。

INVARIANT:
- load_startup: asyncio.gather 并行连接所有 enabled server，单 server 失败不阻塞
- per server: EnvFilter.check_env → MultiServerMCPClient → get_tools → DescriptionScanner → ToolRegistry.register
- refresh: 仅重连 unhealthy server，增量更新 registry
- shutdown: 清理所有连接
- guards 按顺序应用：EnvFilter → DescriptionScanner
"""
from __future__ import annotations

import asyncio
import logging
import shutil
from pathlib import Path
from typing import Any, cast

from langchain_core.tools import BaseTool
from langchain_mcp_adapters.client import MultiServerMCPClient

from engram.backend.agents.agent_tools.mcp_metadata import tag_mcp_tool
from engram.backend.agents.mcp.config import McpConfig, McpServerConfig
from engram.backend.agents.mcp.guards import (
    CredentialSanitizer,
    DescriptionScanner,
    EnvFilter,
    SecurityGuard,
)
from engram.backend.agents.mcp.registry import ToolEntry, ToolRegistry

logger = logging.getLogger(__name__)

# SDK transport 映射：config http → SDK streamable_http
_SDK_TRANSPORT_MAP = {"stdio": "stdio", "sse": "sse", "http": "streamable_http"}
_NODE_COMMANDS = frozenset({"npx", "node", "npm", "npx.cmd", "node.exe", "npm.cmd"})


def _requires_node(server: McpServerConfig) -> bool:
    """仅 stdio + node/npx/npm 命令才需要检查 Node.js 运行时。"""
    if server.transport != "stdio":
        return False
    cmd = (server.command or "").strip()
    if not cmd:
        return False
    return Path(cmd).name.lower() in _NODE_COMMANDS


def _is_node_available(server: McpServerConfig) -> bool:
    cmd = (server.command or "").strip()
    if not cmd:
        return False
    if "/" in cmd or "\\" in cmd:
        return shutil.which(cmd) is not None
    return shutil.which(cmd) is not None and shutil.which("node") is not None


def _build_connection(server: McpServerConfig, filtered_env: dict[str, str]) -> dict[str, Any]:
    """McpServerConfig → SDK connection dict（适配 transport 字段名）。"""
    transport = _SDK_TRANSPORT_MAP.get(server.transport, "stdio")
    conn: dict[str, Any] = {"transport": transport}
    if transport == "stdio":
        conn["command"] = server.command or ""
        conn["args"] = list(server.args)
        conn["env"] = filtered_env
    else:
        conn["url"] = server.url or ""
        conn["headers"] = dict(server.headers)
    return conn


class McpLoader:
    """MCP 连接生命周期管理。

    持有 config + registry + guards 列表。
    load_startup 并行连接，refresh 重连失败 server，shutdown 清理。
    """

    def __init__(
        self,
        config: McpConfig,
        registry: ToolRegistry,
        guards: list[SecurityGuard] | None = None,
    ) -> None:
        self._config = config
        self._registry = registry
        self._guards = guards or [
            EnvFilter(),
            DescriptionScanner(),
        ]
        self._sanitizer = CredentialSanitizer()
        self._clients: dict[str, MultiServerMCPClient] = {}
        self._server_health: dict[str, dict[str, Any]] = {}
        self._lock = asyncio.Lock()

    def get_server_health(self, name: str) -> dict[str, Any] | None:
        info = self._server_health.get(name)
        return dict(info) if info is not None else None

    @property
    def server_health(self) -> dict[str, dict[str, Any]]:
        return {k: dict(v) for k, v in self._server_health.items()}

    def _get_env_guard(self) -> EnvFilter | None:
        """找 EnvFilter guard（env 过滤专用）。"""
        for g in self._guards:
            if isinstance(g, EnvFilter):
                return g
        return None

    def _get_description_guard(self) -> DescriptionScanner | None:
        """找 DescriptionScanner guard（描述扫描专用）。"""
        for g in self._guards:
            if isinstance(g, DescriptionScanner):
                return g
        return None

    def _sanitize(self, value: object) -> str:
        """统一凭据脱敏入口（日志与健康摘要共用）。"""
        return self._sanitizer.sanitize_text(str(value))

    async def _close_client(self, name: str, client: Any) -> None:
        """安全关闭单个 SDK client，异常日志经凭据脱敏。"""
        try:
            if hasattr(client, "__aexit__"):
                await client.__aexit__(None, None, None)
        except Exception as exc:
            logger.warning("shutdown server %s failed: %s", name, self._sanitize(exc))

    async def close_server(self, name: str) -> None:
        """关闭并移除单个 server 的客户端连接与健康状态。"""
        client = self._clients.pop(name, None)
        if client is not None:
            await self._close_client(name, client)
        self._server_health.pop(name, None)

    async def _connect_server(self, server: McpServerConfig) -> list[BaseTool]:
        """连接单个 server，发现并注册工具。失败记为 unhealthy（脱敏）并 raise，且不污染注册表。"""
        # 注册 server.env / server.headers / server.args 中的敏感明文值，确保连接失败/日志/健康摘要零泄漏
        self._sanitizer.register_mapping(server.env)
        self._sanitizer.register_mapping(server.headers)
        self._sanitizer.register_args(server.args)
        if _requires_node(server) and not _is_node_available(server):
            err = self._sanitize(f"Node.js / npx not found for stdio server '{server.name}'")
            self._server_health[server.name] = {
                "status": "unhealthy",
                "error": err,
            }
            raise RuntimeError(err)

        client: Any = None
        try:
            env_guard = self._get_env_guard()
            filtered_env = env_guard.check_env(server.env) if env_guard else dict(server.env)
            connection = _build_connection(server, filtered_env)
            client = MultiServerMCPClient(cast("dict[str, Any]", {server.name: connection}))
            try:
                tools = await asyncio.wait_for(
                    client.get_tools(),
                    timeout=server.connect_timeout,
                )
            except TimeoutError:
                raise RuntimeError(
                    f"server {server.name} connect timeout ({server.connect_timeout}s)"
                )
            old_client = self._clients.pop(server.name, None)
            if old_client is not None:
                await self._close_client(server.name, old_client)
            self._registry.clear_server(server.name)
            registered = self._register_tools(server, tools)
            self._clients[server.name] = client
        except Exception as exc:
            if client is not None and self._clients.get(server.name) is not client:
                await self._close_client(server.name, client)
            sanitized_err = self._sanitize(exc)
            self._server_health[server.name] = {
                "status": "unhealthy",
                "error": sanitized_err,
            }
            raise RuntimeError(sanitized_err) from None
        self._server_health[server.name] = {"status": "healthy", "error": None}
        return registered

    def _register_tools(self, server: McpServerConfig, tools: list[BaseTool]) -> list[BaseTool]:
        """注册工具到 registry，应用 include/exclude 过滤 + 描述扫描。"""
        desc_guard = self._get_description_guard()
        include_set = set(server.include_tools) if server.include_tools else None
        exclude_set = set(server.exclude_tools)
        metadata = self._config.tool_metadata
        registered: list[BaseTool] = []
        for tool in tools:
            name = tool.name
            if include_set is not None and name not in include_set:
                logger.info("tool %s not in include list, skip", name)
                continue
            if name in exclude_set:
                logger.info("tool %s in exclude list, skip", name)
                continue
            if desc_guard and desc_guard.scan_description(name, tool.description or ""):
                logger.warning("tool %s description suspicious, skip registration", name)
                continue
            entry = ToolEntry(
                tool=tool,
                source="mcp",
                server_name=server.name,
                metadata=dict(metadata.get(name, {})),
            )
            if self._registry.register(entry):
                tag_mcp_tool(tool, server_name=server.name)
                registered.append(tool)
        logger.info(
            "server %s: %d/%d tools registered",
            server.name, len(registered), len(tools),
        )
        return registered

    async def load_startup(self) -> list[BaseTool]:
        """并行连接所有 enabled server，单 server 失败不阻塞。

        per server 失败 → logger.error + mark_unhealthy，其余继续。
        """
        enabled_servers = [s for s in self._config.servers.values() if s.enabled]
        if not enabled_servers:
            logger.info("no enabled MCP servers, skip loading")
            return []
        tasks = [self._connect_server(server) for server in enabled_servers]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        all_tools: list[BaseTool] = []
        for server, result in zip(enabled_servers, results):
            if isinstance(result, BaseException):
                if not isinstance(result, Exception):
                    raise result
                sanitized_err = self._sanitize(result)
                logger.error("server %s failed: %s", server.name, sanitized_err)
                self._server_health[server.name] = {
                    "status": "unhealthy",
                    "error": sanitized_err,
                }
                for tool_name in self._config.tool_metadata:
                    if self._config.tool_metadata[tool_name].get("source") == "mcp":
                        self._registry.mark_unhealthy(tool_name)
                continue
            all_tools.extend(result)
        logger.info(
            "MCP startup complete: %d servers, %d tools total",
            len(enabled_servers), len(all_tools),
        )
        return all_tools

    async def refresh(self, config: McpConfig | None = None) -> list[BaseTool]:
        """关闭旧连接、清空并重建 MCP 注册项，重新连接所有 enabled server。"""
        async with self._lock:
            await self.shutdown()
            if config is not None:
                self._config = config
                self._registry.update_config(config)
            self._registry.clear_source("mcp")
            self._server_health.clear()
            enabled_servers = [s for s in self._config.servers.values() if s.enabled]
            if not enabled_servers:
                logger.info("refresh complete: no enabled MCP servers")
                return []
            tasks = [self._connect_server(server) for server in enabled_servers]
            results = await asyncio.gather(*tasks, return_exceptions=True)
            all_tools: list[BaseTool] = []
            for server, result in zip(enabled_servers, results):
                if isinstance(result, BaseException):
                    if not isinstance(result, Exception):
                        raise result
                    sanitized_err = self._sanitize(result)
                    self._server_health[server.name] = {
                        "status": "unhealthy",
                        "error": sanitized_err,
                    }
                    logger.warning("refresh server %s failed: %s", server.name, sanitized_err)
                else:
                    all_tools.extend(result)
                    logger.info("refresh server %s ok: %d tools", server.name, len(result))
            return all_tools

    async def shutdown(self) -> None:
        """清理所有连接。SDK client 通过 __aexit__ 清理。"""
        for name, client in list(self._clients.items()):
            await self._close_client(name, client)
        self._clients.clear()
        logger.info("MCP loader shutdown complete")

    @property
    def sanitizer(self) -> CredentialSanitizer:
        """暴露 sanitizer 供 audit middleware 用。"""
        return self._sanitizer
