"""SpecialistMcpHttpBridge — 进程内环回 HTTP JSON-RPC Bridge（消除 Pi 每次调工具拉起 Python 子进程开销）。

设计：
- 进程内单例惰性启动（ThreadingHTTPServer 监听 127.0.0.1:0）
- 仅本地环回访问 + 随机 Bearer Token 校验
- 直接复用内存中的 SandboxProvider.get(sandbox_id) 与 SpecialistMcpServer 8 工具分发及 write_root 隔离
- 随进程退出自动关闭，不破坏既有 stdio 模式（保留作回退）
"""
from __future__ import annotations

import json
import logging
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from engram.backend.agents.multiagent.mcp.specialist_mcp_server import (
    SpecialistMcpServer,
    _tool_definitions,
)
from engram.backend.agents.sandbox.exceptions import SandboxError

logger = logging.getLogger(__name__)

_BRIDGE_LOCK = threading.Lock()
_BRIDGE_SINGLETON: SpecialistMcpHttpBridge | None = None


class SpecialistMcpHttpBridge:
    """In-process loopback HTTP JSON-RPC bridge over live SandboxProvider."""

    def __init__(self, sandbox_provider: Any | None = None) -> None:
        self._provider_lock = threading.Lock()
        self._sandbox_provider = sandbox_provider
        self._token = secrets.token_urlsafe(32)
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._port: int | None = None

    @property
    def token(self) -> str:
        return self._token

    @property
    def url(self) -> str:
        port = self.ensure_started()
        return f"http://127.0.0.1:{port}/mcp"

    def set_sandbox_provider(self, sandbox_provider: Any | None) -> None:
        if sandbox_provider is None:
            return
        with self._provider_lock:
            self._sandbox_provider = sandbox_provider

    def _get_sandbox(self, sandbox_id: str) -> Any | None:
        with self._provider_lock:
            provider = self._sandbox_provider
        if provider is None or not hasattr(provider, "get"):
            return None
        return provider.get(sandbox_id)

    def ensure_started(self) -> int:
        with self._provider_lock:
            if self._server is not None and self._port is not None:
                return self._port

            bridge = self

            class _Handler(BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"

                def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                    return

                def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
                    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    self.send_response(status_code)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(raw)

                def do_POST(self) -> None:  # noqa: N802
                    auth = self.headers.get("Authorization", "")
                    if auth != f"Bearer {bridge._token}":
                        self._send_json(401, {"error": "unauthorized"})
                        return
                    try:
                        length = int(self.headers.get("Content-Length", "0") or "0")
                    except ValueError:
                        length = 0
                    raw_body = self.rfile.read(max(0, length))
                    try:
                        req = json.loads(raw_body.decode("utf-8"))
                    except Exception:
                        self._send_json(
                            400,
                            {
                                "jsonrpc": "2.0",
                                "id": None,
                                "error": {"code": -32700, "message": "Parse error"},
                            },
                        )
                        return

                    req_id = req.get("id")
                    method = req.get("method")
                    params = req.get("params") or {}
                    sandbox_id = (
                        self.headers.get("X-Engram-Sandbox-Id")
                        or params.get("sandbox_id")
                        or ""
                    ).strip()
                    write_root = (
                        self.headers.get("X-Engram-Write-Root")
                        or params.get("write_root")
                        or ""
                    ).strip() or None

                    if method == "initialize":
                        self._send_json(
                            200,
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "result": {
                                    "protocolVersion": "2024-11-05",
                                    "capabilities": {"tools": {}},
                                    "serverInfo": {
                                        "name": "engram-specialist-mcp-http",
                                        "version": "0.2.0",
                                    },
                                },
                            },
                        )
                        return

                    if method == "tools/list":
                        self._send_json(
                            200,
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "result": {"tools": _tool_definitions()},
                            },
                        )
                        return

                    if method == "tools/call":
                        tool_name = str(params.get("name") or "")
                        arguments = params.get("arguments") or {}
                        if not sandbox_id:
                            self._send_json(
                                200,
                                {
                                    "jsonrpc": "2.0",
                                    "id": req_id,
                                    "result": {
                                        "content": [
                                            {"type": "text", "text": "missing sandbox_id"}
                                        ],
                                        "isError": True,
                                    },
                                },
                            )
                            return
                        sandbox = bridge._get_sandbox(sandbox_id)
                        if sandbox is None:
                            self._send_json(
                                200,
                                {
                                    "jsonrpc": "2.0",
                                    "id": req_id,
                                    "result": {
                                        "content": [
                                            {
                                                "type": "text",
                                                "text": f"sandbox '{sandbox_id}' not found",
                                            }
                                        ],
                                        "isError": True,
                                    },
                                },
                            )
                            return
                        server = SpecialistMcpServer(sandbox, write_root=write_root)
                        try:
                            output = server.call_tool(tool_name, arguments)
                            self._send_json(
                                200,
                                {
                                    "jsonrpc": "2.0",
                                    "id": req_id,
                                    "result": {
                                        "content": [{"type": "text", "text": output}],
                                        "isError": False,
                                    },
                                },
                            )
                        except (SandboxError, ValueError, KeyError, TypeError) as exc:
                            self._send_json(
                                200,
                                {
                                    "jsonrpc": "2.0",
                                    "id": req_id,
                                    "result": {
                                        "content": [{"type": "text", "text": str(exc)}],
                                        "isError": True,
                                    },
                                },
                            )
                        return

                    self._send_json(
                        200,
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {
                                "code": -32601,
                                "message": f"Method not found: {method}",
                            },
                        },
                    )

            server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
            server.daemon_threads = True
            self._server = server
            self._port = int(server.server_address[1])
            thread = threading.Thread(
                target=server.serve_forever,
                name="engram-specialist-mcp-http",
                daemon=True,
            )
            thread.start()
            self._thread = thread
            return self._port

    def shutdown(self) -> None:
        with self._provider_lock:
            server = self._server
            self._server = None
            self._port = None
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                pass


def get_http_mcp_bridge(sandbox_provider: Any | None = None) -> SpecialistMcpHttpBridge | None:
    """Return process-wide SpecialistMcpHttpBridge bound to sandbox_provider."""
    global _BRIDGE_SINGLETON
    if sandbox_provider is None:
        return None
    with _BRIDGE_LOCK:
        if _BRIDGE_SINGLETON is None:
            _BRIDGE_SINGLETON = SpecialistMcpHttpBridge(sandbox_provider)
        else:
            _BRIDGE_SINGLETON.set_sandbox_provider(sandbox_provider)
        return _BRIDGE_SINGLETON
