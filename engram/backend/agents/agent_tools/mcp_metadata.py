from __future__ import annotations

from typing import Any

from langchain_core.tools import BaseTool

MCP_TOOL_METADATA_KEY = "engram_mcp"
MCP_SERVER_METADATA_KEY = "engram_mcp_server"


def tag_mcp_tool(tool: BaseTool, server_name: str | None = None) -> BaseTool:
    meta = {**(tool.metadata or {}), MCP_TOOL_METADATA_KEY: True}
    if server_name is not None:
        meta[MCP_SERVER_METADATA_KEY] = server_name
    tool.metadata = meta
    return tool


def is_mcp_tool(tool: BaseTool) -> bool:
    return bool((tool.metadata or {}).get(MCP_TOOL_METADATA_KEY))


def count_mcp_tools(runtime: Any) -> int:
    """统计当前 runtime 实际加载的 MCP 工具数（优先 mcp_manager，回退 capability_registry.tools）。"""
    if runtime is None:
        return 0
    mcp_mgr = getattr(runtime, "mcp_manager", None)
    if mcp_mgr is not None and hasattr(mcp_mgr, "get_tools"):
        try:
            mcp_tools = mcp_mgr.get_tools(["core", "deferred"])
            if isinstance(mcp_tools, (list, tuple, set)):
                return len(mcp_tools)
        except Exception:
            pass
    reg = getattr(runtime, "capability_registry", None)
    tools = getattr(reg, "tools", None) if reg is not None else None
    if isinstance(tools, dict):
        return sum(
            1 for name, t in tools.items()
            if name != "web_search_mcp" and is_mcp_tool(t)
        )
    return 0
