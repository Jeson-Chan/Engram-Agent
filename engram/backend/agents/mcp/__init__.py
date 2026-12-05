"""MCP 管理模块层 — 配置化注册、熔断器、fallback、安全层、审计。

公共 API：config / registry / health / loader / audit / 门面 McpManager。
"""
import asyncio
import logging
import os

from engram.backend.agents.mcp.audit import McpAuditMiddleware
from engram.backend.agents.mcp.config import (
    McpConfig,
    McpServerConfig,
    load_mcp_config,
    save_mcp_config,
)
from engram.backend.agents.mcp.health import CircuitBreaker
from engram.backend.agents.mcp.loader import McpLoader
from engram.backend.agents.mcp.registry import ToolEntry, ToolRegistry

logger = logging.getLogger(__name__)

__all__ = [
    "McpConfig",
    "McpServerConfig",
    "load_mcp_config",
    "save_mcp_config",
    "CircuitBreaker",
    "ToolEntry",
    "ToolRegistry",
    "McpLoader",
    "McpAuditMiddleware",
    "McpManager",
    "build_mcp_manager",
]


class McpManager:
    """MCP 管理门面。聚合 config + registry + loader + audit。

    INVARIANT:
    - bootstrap 构造一次，随 AppRuntime 生命周期
    - load_startup() eager 并行连接，失败不阻塞
    - add_server() 运行时单 server 加载，串行加锁
    - get_tools(groups) 供 agent 注入
    - get_audit_middleware() 供 middleware 链注入
    - shutdown() 清理连接
    - switch_expert_mode 不重建（只调 get_tools 切 group）
    """

    def __init__(
        self,
        config: McpConfig,
        config_path: str | None = None,
        *,
        reload_from_disk: bool = False,
    ) -> None:
        self._config = config
        self._config_path = config_path
        self._reload_from_disk = reload_from_disk
        self._registry = ToolRegistry(config)
        self._loader = McpLoader(config, self._registry)
        self._audit = McpAuditMiddleware(self._registry, self._loader.sanitizer)
        self._lifecycle_lock = asyncio.Lock()
        self._add_lock = self._lifecycle_lock

    async def load_startup(self) -> None:
        """eager 并行连接所有 enabled server，失败不阻塞。"""
        async with self._lifecycle_lock:
            await self._loader.load_startup()

    async def refresh(self, *, reload_config: bool | None = None) -> None:
        """重读配置文件（若启用）并重建全部 MCP server 连接。"""
        async with self._lifecycle_lock:
            should_reload = (
                reload_config
                if reload_config is not None
                else (
                    self._reload_from_disk
                    or self._config_path is not None
                    or bool(os.environ.get("ENGRAM_MCP_CONFIG_PATH"))
                )
            )
            if should_reload:
                self._config = load_mcp_config(self._config_path)
            await self._loader.refresh(self._config)

    async def add_server(self, server_config: McpServerConfig) -> bool:
        """运行时加载单个 MCP server。与 load_startup/refresh/shutdown 共享生命周期互斥锁。

        成功 → 注册到 registry + 持久化 + 返 True。
        失败 → 脱敏 logger.error，不改 registry 与磁盘配置，返 False。
        """
        async with self._lifecycle_lock:
            if not server_config.enabled:
                self._registry.clear_server(server_config.name)
                await self._loader.close_server(server_config.name)
                self._config.servers[server_config.name] = server_config
                self._persist_server(server_config)
                return True
            try:
                await self._loader._connect_server(server_config)
            except Exception as exc:
                sanitized_err = self._loader.sanitizer.sanitize_text(str(exc))
                logger.error(
                    "add_server %s failed: %s", server_config.name, sanitized_err,
                )
                return False
            self._config.servers[server_config.name] = server_config
            self._persist_server(server_config)
            return True

    async def remove_server(self, name: str) -> bool:
        """移除已配置的 MCP server 并持久化，串行复用生命周期互斥锁。"""
        async with self._lifecycle_lock:
            if name not in self._config.servers:
                return False
            self._registry.clear_server(name)
            await self._loader.close_server(name)
            self._config.servers.pop(name, None)
            save_mcp_config(self._config, self._config_path)
            return True

    def _persist_server(self, server_config: McpServerConfig) -> None:
        """写回 YAML（追加到 servers 段，不覆盖现有）。敏感信息转 ${VAR} 占位。"""
        save_mcp_config(self._config, self._config_path)

    def list_servers(self) -> list[dict]:
        """返回已加载 server 列表 + 状态。供 TUI 面板展示。

        返回 [{name, transport, tool_count, health_state}]。
        """
        entries_snapshot = self._registry.snapshot_entries()
        servers_snapshot = list(self._config.servers.items())
        result: list[dict] = []
        for name, server in servers_snapshot:
            server_entries = [e for e in entries_snapshot if e.server_name == name]
            tool_count = len(server_entries)
            health = "healthy"
            health_info = self._loader.get_server_health(name)
            if health_info and health_info.get("status") == "unhealthy":
                health = "unhealthy"
            else:
                for entry in server_entries:
                    if entry.breaker.state != "closed":
                        health = "unhealthy"
                        break
            item: dict = {
                "name": name,
                "transport": server.transport,
                "tool_count": tool_count,
                "health_state": health,
            }
            if health_info and health_info.get("error"):
                item["error"] = self._loader.sanitizer.sanitize_text(str(health_info["error"]))
            result.append(item)
        return result

    def get_tools(
        self,
        groups: list[str],
        *,
        sources: set[str] | list[str] | tuple[str, ...] | None = ("mcp",),
    ) -> list:
        """按 group 返回工具列表，默认仅导出 MCP 工具。"""
        return self._registry.get_tools_by_group(groups, sources=sources)

    def register_external_tools(
        self,
        *,
        builtin_tools: list | None = None,
        sandbox_tools: list | None = None,
    ) -> None:
        """将 builtin / sandbox 工具注入 ToolRegistry 以支持 fallback_chains 解析。"""
        for t in builtin_tools or ():
            self._registry.register(ToolEntry(
                tool=t,
                source="builtin",
                metadata=dict(self._config.tool_metadata.get(t.name, {})),
            ))
        for t in sandbox_tools or ():
            self._registry.register(ToolEntry(
                tool=t,
                source="sandbox",
                metadata=dict(self._config.tool_metadata.get(t.name, {})),
            ))

    def get_audit_middleware(self) -> McpAuditMiddleware:
        """供 middleware 链注入。"""
        return self._audit

    @property
    def registry(self) -> ToolRegistry:
        """供外化层取 tool_metadata。"""
        return self._registry

    @property
    def loader(self) -> McpLoader:
        """供 reload_mcp_tools 取连接状态。"""
        return self._loader

    async def shutdown(self) -> None:
        """清理所有连接。"""
        async with self._lifecycle_lock:
            await self._loader.shutdown()


def build_mcp_manager(config_path: str | None = None) -> McpManager | None:
    """从 .env 读开关 + YAML 加载。enabled=false 返 None；enabled=true 时空配置也返回可用 McpManager。

    读 ENGRAM_MCP_ENABLED（缺省 false）+ ENGRAM_MCP_CONFIG_PATH。
    """
    enabled = os.environ.get("ENGRAM_MCP_ENABLED", "false").lower() == "true"
    if not enabled:
        return None
    config = load_mcp_config(config_path)
    return McpManager(config, config_path=config_path, reload_from_disk=True)
