"""Engram TUI — 全屏终端应用（textual 驱动）。

与 ``app/cli/``（传统滚动 CLI）并行。``engram`` 默认启动 TUI；
传统 CLI 路径可通过 ``engram cli`` 启动。

采用 Gateway-First 架构，通过 ``app/client/gateway_client.py`` 消费 Gateway SSE
并映射为 ``app/schemas/stream_events.py`` 的 ``StreamEvent``，由 textual Widget 渲染。
"""

from engram.backend.app.tui.app import EngramTUI

__all__ = ["EngramTUI"]
