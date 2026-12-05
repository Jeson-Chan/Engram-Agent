"""B11+ /mcp 命令单测（Phase 4 Gateway-First）— list 展示 + reload pending + 未启用/离线。"""
from __future__ import annotations

from io import StringIO
from typing import Any

from rich.console import Console

from engram.backend.app.cli.commands import CommandContext, _cmd_mcp, handle_command


class _FakeMcpGateway:
    def __init__(self, servers: list[dict[str, Any]] | None = None, *, enabled: bool = True) -> None:
        self._servers = servers if servers is not None else []
        self._enabled = enabled

    def list_mcp_servers(self) -> dict[str, Any]:
        return {
            "enabled": self._enabled,
            "servers": list(self._servers),
            "mcp_tool_count": sum(int(s.get("tool_count", 0)) for s in self._servers),
        }


def _ctx(state: dict[str, Any], arg: str, gateway: Any = None) -> CommandContext:
    return CommandContext(
        console=Console(file=StringIO(), force_terminal=False),
        renderer=None,
        state=state,
        gateway=gateway,
        arg=arg,
    )


def test_mcp_list_with_manager() -> None:
    servers = [
        {"name": "tavily", "transport": "stdio", "tool_count": 3, "health_state": "healthy"},
        {"name": "broken", "transport": "stdio", "tool_count": 0, "health_state": "unhealthy"},
    ]
    ctx = _ctx({}, "list", gateway=_FakeMcpGateway(servers))
    _cmd_mcp(ctx)
    out = str(getattr(ctx.console.file, "getvalue")())
    assert "tavily" in out and "broken" in out


def test_mcp_list_no_manager() -> None:
    ctx = _ctx({}, "list", gateway=_FakeMcpGateway([], enabled=False))
    _cmd_mcp(ctx)
    out = str(getattr(ctx.console.file, "getvalue")())
    assert "not enabled" in out


def test_mcp_list_empty_servers() -> None:
    ctx = _ctx({}, "list", gateway=_FakeMcpGateway([]))
    _cmd_mcp(ctx)
    out = str(getattr(ctx.console.file, "getvalue")())
    assert "No MCP servers configured" in out


def test_mcp_reload_sets_pending() -> None:
    state: dict[str, Any] = {}
    _cmd_mcp(_ctx(state, "reload", gateway=_FakeMcpGateway()))
    assert state["pending_mcp_reload"] is True


def test_mcp_reload_no_manager_still_sets_pending() -> None:
    state: dict[str, Any] = {}
    _cmd_mcp(_ctx(state, "reload", gateway=None))
    assert state["pending_mcp_reload"] is True


def test_mcp_no_arg_usage() -> None:
    ctx = _ctx({}, "", gateway=_FakeMcpGateway())
    _cmd_mcp(ctx)
    out = str(getattr(ctx.console.file, "getvalue")())
    assert "Usage:" in out


def test_handle_command_dispatches_mcp_reload() -> None:
    state: dict[str, Any] = {}
    console = Console(file=StringIO(), force_terminal=False)
    handle_command("/mcp reload", console, None, state, None)
    assert state["pending_mcp_reload"] is True


def test_handle_command_dispatches_mcp_list() -> None:
    gw = _FakeMcpGateway([{"name": "x", "transport": "stdio", "tool_count": 1, "health_state": "healthy"}])
    buf = StringIO()
    console = Console(file=buf, force_terminal=False)
    handle_command("/mcp list", console, None, {}, gw)
    assert "x" in buf.getvalue()
