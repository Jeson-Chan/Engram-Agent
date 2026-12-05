"""`python -m engram.backend.app.gateway` — Windows 兼容启动入口。

用法：python -m engram.backend.app.gateway [--host H] [--port P] [--log-level L]
"""

from __future__ import annotations

import argparse
import os


def main() -> None:
    default_host = os.environ.get("ENGRAM_GATEWAY_HOST", "").strip() or "127.0.0.1"
    default_port = int(os.environ.get("ENGRAM_GATEWAY_PORT", "").strip() or "8000")
    parser = argparse.ArgumentParser(
        prog="python -m engram.backend.app.gateway",
        description="Engram gateway (Windows-compatible Selector event loop)",
    )
    parser.add_argument("--host", default=default_host)
    parser.add_argument("--port", type=int, default=default_port)
    parser.add_argument("--log-level", default="info")
    args = parser.parse_args()

    from engram.backend.app.gateway.entry import run_gateway

    run_gateway(host=args.host, port=args.port, log_level=args.log_level)


if __name__ == "__main__":
    main()
