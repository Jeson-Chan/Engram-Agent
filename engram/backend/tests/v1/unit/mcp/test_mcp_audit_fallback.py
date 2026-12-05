from __future__ import annotations

import asyncio

import pytest
from langchain_core.messages import ToolMessage
from langchain_core.tools import tool

from engram.backend.agents.mcp.audit import McpAuditMiddleware
from engram.backend.agents.mcp.config import McpConfig
from engram.backend.agents.mcp.registry import ToolEntry, ToolRegistry


@tool("primary_search")
def _primary_search(query: str) -> str:
    """primary"""
    return f"primary:{query}"


@tool("ddg_fallback")
def _ddg_fallback(query: str) -> str:
    """builtin fallback"""
    return f"builtin_ok:{query}"


@tool("bash_fallback")
def _bash_fallback(query: str) -> str:
    """sandbox fallback"""
    return f"sandbox_ok:{query}"


@tool("alt_mcp_tool")
def _alt_mcp_tool(query: str) -> str:
    """server fallback"""
    return f"mcp_ok:{query}"


@tool("broken_fallback")
def _broken_fallback(query: str) -> str:
    """broken fallback"""
    raise RuntimeError("fallback failed with Bearer fb_secret_token_999")


class _FakeJournal:
    def __init__(self) -> None:
        self.events: list[dict] = []

    def append(self, event_type: str, payload: dict | None = None) -> None:
        self.events.append({"event_type": event_type, "payload": payload or {}})


class _FakeRuntime:
    def __init__(self, journal) -> None:
        self.context = {"journal": journal}


class _FakeRequest:
    def __init__(self, tool_call: dict, runtime) -> None:
        self.tool_call = tool_call
        self.runtime = runtime
        self.state = {}


def test_exception_is_sanitized_before_re_raise() -> None:
    """无 fallback 时异常文本经脱敏后再抛出，且不挂 __cause__/__context__ 泄漏原文。"""
    reg = ToolRegistry()
    reg.register(ToolEntry(tool=_primary_search, source="mcp", server_name="srv1"))
    journal = _FakeJournal()
    mw = McpAuditMiddleware(reg)
    req = _FakeRequest({"name": "primary_search", "id": "call_sec", "args": {"query": "x"}}, _FakeRuntime(journal))

    async def _handler(_req):
        raise ValueError("upstream failed: Bearer super_secret_token_12345 and ghp_abcdefghijklmnopqrstuvwxyz0123456789")

    with pytest.raises(ValueError) as exc_info:
        asyncio.run(mw.awrap_tool_call(req, _handler))

    msg = str(exc_info.value)
    assert "super_secret_token_12345" not in msg
    assert "ghp_abc" not in msg
    assert "[REDACTED]" in msg
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert journal.events[0]["payload"]["status"] == "error"
    assert "super_secret_token_12345" not in journal.events[0]["payload"]["error"]


def test_circuit_open_routes_through_fallback_chain() -> None:
    """熔断打开时按 fallback_chains 透明切换至健康备选工具（含 builtin:*）。"""
    cfg = McpConfig(fallback_chains={"primary_search": ["srv1:primary_search", "builtin:ddg_fallback"]})
    reg = ToolRegistry(cfg)
    reg.register(ToolEntry(tool=_primary_search, source="mcp", server_name="srv1"))
    reg.register(ToolEntry(tool=_ddg_fallback, source="builtin"))

    for _ in range(3):
        reg.mark_unhealthy("primary_search")

    journal = _FakeJournal()
    mw = McpAuditMiddleware(reg)
    req = _FakeRequest({"name": "primary_search", "id": "call_cb", "args": {"query": "engram"}}, _FakeRuntime(journal))

    async def _handler(_req):
        raise AssertionError("primary handler must not run when circuit is open")

    result = asyncio.run(mw.awrap_tool_call(req, _handler))
    assert isinstance(result, ToolMessage)
    assert result.tool_call_id == "call_cb"
    assert result.content == "builtin_ok:engram"
    event_types = [e["event_type"] for e in journal.events]
    assert "tool.fallback" in event_types
    fb_evt = next(e for e in journal.events if e["event_type"] == "tool.fallback")
    assert fb_evt["payload"]["primary_tool"] == "primary_search"
    assert fb_evt["payload"]["fallback_tool"] == "ddg_fallback"
    assert fb_evt["payload"]["reason"] == "circuit_open"


@pytest.mark.parametrize(
    ("chain_entry", "fb_tool", "fb_source", "fb_server", "expected"),
    [
        ("builtin:ddg_fallback", _ddg_fallback, "builtin", None, "builtin_ok:q1"),
        ("sandbox:bash_fallback", _bash_fallback, "sandbox", None, "sandbox_ok:q1"),
        ("srv2:alt_mcp_tool", _alt_mcp_tool, "mcp", "srv2", "mcp_ok:q1"),
    ],
)
def test_single_call_error_switches_to_healthy_fallback(
    chain_entry: str, fb_tool, fb_source: str, fb_server: str | None, expected: str
) -> None:
    """单次调用抛错时自动切换 fallback_chains 中首个健康备选工具（支持 builtin/sandbox/server:tool）。"""
    cfg = McpConfig(fallback_chains={"primary_search": ["srv1:primary_search", chain_entry]})
    reg = ToolRegistry(cfg)
    reg.register(ToolEntry(tool=_primary_search, source="mcp", server_name="srv1"))
    reg.register(ToolEntry(tool=fb_tool, source=fb_source, server_name=fb_server))

    journal = _FakeJournal()
    mw = McpAuditMiddleware(reg)
    req = _FakeRequest({"name": "primary_search", "id": "call_err", "args": {"query": "q1"}}, _FakeRuntime(journal))

    async def _handler(_req):
        raise RuntimeError("transient error")

    result = asyncio.run(mw.awrap_tool_call(req, _handler))
    assert isinstance(result, ToolMessage)
    assert result.tool_call_id == "call_err"
    assert result.content == expected
    assert reg.get("primary_search").breaker.failure_count == 1
    fb_evt = next(e for e in journal.events if e["event_type"] == "tool.fallback")
    assert fb_evt["payload"]["reason"] == "error"
    assert fb_evt["payload"]["fallback_source"] == fb_source


def test_fallback_error_also_sanitized() -> None:
    """备选工具也抛出含凭据的异常时，向外抛出的异常同样经过脱敏。"""
    cfg = McpConfig(fallback_chains={"primary_search": ["srv2:broken_fallback"]})
    reg = ToolRegistry(cfg)
    reg.register(ToolEntry(tool=_primary_search, source="mcp", server_name="srv1"))
    reg.register(ToolEntry(tool=_broken_fallback, source="mcp", server_name="srv2"))

    journal = _FakeJournal()
    mw = McpAuditMiddleware(reg)
    req = _FakeRequest({"name": "primary_search", "id": "call_both_fail", "args": {"query": "q"}}, _FakeRuntime(journal))

    async def _handler(_req):
        raise RuntimeError("primary Bearer pri_secret_123")

    with pytest.raises(RuntimeError) as exc_info:
        asyncio.run(mw.awrap_tool_call(req, _handler))

    assert "fb_secret_token_999" not in str(exc_info.value)
    assert "pri_secret_123" not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)
