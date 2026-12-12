"""Multi-Agent Runtime 层 — specialist 裸执行实现。

CodexRuntime（ACP）/ ClaudeCodeRuntime（CLI）/ PiRuntime（RPC mode）/ SubagentRuntime（进程内）。
sync only MVP（INV#5），每次 invoke 启动 + 完成关闭（不做 pool）。
"""
from __future__ import annotations

import json
from typing import Any


def append_sandbox_url_args(
    cmd_args: list[str],
    sandbox_provider: Any | None,
    sandbox_id: str,
) -> None:
    """向 MCP command args 追加 --sandbox-url + --sandbox-root 或 --path-mappings-json。

    块 D3：specialist runtime 透传 sandbox_url，让 specialist_mcp_server 连 lead Docker 容器。
    Local 模式（get_sandbox_info 返 None 或空 sandbox_url）下若 provider 暴露非空 _path_mappings，
    则透传 --path-mappings-json，让 fallback LocalRuntime 复用同一套路径映射。
    """
    if sandbox_provider is None:
        return
    info = sandbox_provider.get_sandbox_info(sandbox_id)
    if info is not None and info.sandbox_url:
        cmd_args.extend(["--sandbox-url", info.sandbox_url])
        sandbox_root = getattr(sandbox_provider, "_sandbox_root", None)
        if sandbox_root is not None:
            cmd_args.extend(["--sandbox-root", str(sandbox_root)])
        return

    raw_mappings = getattr(sandbox_provider, "_path_mappings", None)
    if not isinstance(raw_mappings, (list, tuple)) or len(raw_mappings) == 0:
        return
    serialized = [
        {
            "container_path": m.container_path,
            "local_path": m.local_path,
            "read_only": bool(getattr(m, "read_only", False)),
        }
        for m in raw_mappings
        if isinstance(getattr(m, "container_path", None), str)
        and isinstance(getattr(m, "local_path", None), str)
    ]
    if serialized:
        cmd_args.extend(
            ["--path-mappings-json", json.dumps(serialized, ensure_ascii=False)]
        )
