from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from dotenv import load_dotenv

from engram.backend.app.client.gateway_client import (
    GatewayClient,
    GatewayConnectionError,
    GatewayRunError,
    materialize_run_artifacts,
)
from engram.backend.app.client.gateway_supervisor import (
    GatewaySupervisor,
    GatewaySupervisorError,
)
from engram.backend.app.gateway.auth import is_loopback_host

# 显式从项目根加载 .env——load_dotenv() 默认只查 CWD，从非项目根启动时
# ENGRAM_SKILL_* 等配置不进 env（CWD-relative），导致 skill 模块被误跳过。
# main.py 位于 engram/backend/app/cli/，parents[4] 即项目根。
_PROJECT_ROOT = Path(__file__).parents[4]
load_dotenv(_PROJECT_ROOT / ".env")


def _resolve_target_gateway(gateway_url: str | None) -> tuple[str, bool]:
    """解析目标 Gateway URL 并判断是否连接远端网关。"""
    target_url = (
        (gateway_url or "").strip()
        or os.environ.get("ENGRAM_GATEWAY_URL", "").strip()
        or "http://127.0.0.1:8000"
    )
    parsed_host = urlparse(target_url).hostname or "127.0.0.1"
    return target_url, not is_loopback_host(parsed_host)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="engram")
    parser.add_argument("--provider", default=None)
    parser.add_argument("--model", default=None)
    parser.add_argument(
        "--gateway-url",
        default=None,
        help="target gateway URL (defaults to ENGRAM_GATEWAY_URL or http://127.0.0.1:8000)",
    )
    subparsers = parser.add_subparsers(dest="command")

    init_parser = subparsers.add_parser(
        "init", help="探测本机环境并生成显式 .env（密钥 + 授权开关）",
    )
    init_parser.add_argument(
        "--force", action="store_true", help="重新生成已有 .env（先备份为 .env.bak）",
    )

    doctor_parser = subparsers.add_parser(
        "doctor", help="能力三态矩阵 + 连通性检查（on / off / broken）",
    )
    doctor_parser.add_argument("--json", action="store_true", help="输出 JSON（CI/脚本用）")

    run_parser = subparsers.add_parser("run")
    run_parser.add_argument("question")
    run_parser.add_argument("--expert", action="store_true", default=True, help="enable expert mode (deep research, default for run)")
    run_parser.add_argument("--no-expert", action="store_false", dest="expert", help="disable expert mode (lightweight)")
    run_parser.add_argument("--thread-id", default="default-thread")
    run_parser.add_argument("--run-id", default=None)
    run_parser.add_argument("--logs-root", default=None)
    run_parser.add_argument("--no-artifact", action="store_true")
    run_parser.add_argument(
        "--gateway-url",
        default=argparse.SUPPRESS,
        help="target gateway URL (defaults to ENGRAM_GATEWAY_URL or http://127.0.0.1:8000)",
    )

    args = parser.parse_args(argv)

    # init/doctor 是宿主机维护命令：不触发首启向导，.env 缺失也能运行
    if args.command == "init":
        from engram.backend.app.cli.init_cmd import run_init
        return run_init(_PROJECT_ROOT, force=args.force)

    if args.command == "doctor":
        from engram.backend.app.cli.doctor import run_doctor
        return run_doctor(_PROJECT_ROOT, as_json=args.json)

    target_url, is_remote = _resolve_target_gateway(getattr(args, "gateway_url", None))
    if not is_remote:
        from engram.backend.app.cli.setup_wizard import ensure_config
        if not ensure_config(_PROJECT_ROOT):
            return 1
        load_dotenv(_PROJECT_ROOT / ".env", override=True)

    if args.command == "run":
        return _run_via_gateway(args)

    if args.command is None:
        return run_chat(
            provider=args.provider,
            model=args.model,
            gateway_url=target_url,
            is_remote=is_remote,
        )

    return 1


def _run_via_gateway(
    args: Any,
    *,
    supervisor_factory: Any = None,
    client_factory: Any = None,
) -> int:
    """`engram run` 统一网关客户端路径（Phase 1 脚本兼容契约）。

    退出码：
    - 0:   成功
    - 1:   运行/配置/业务错误
    - 2:   网关连接/托管启动/端口冲突/鉴权失败
    - 130: 用户中断（KeyboardInterrupt）
    """
    sup_cls = supervisor_factory or GatewaySupervisor
    cli_cls = client_factory or GatewayClient
    gateway_url = getattr(args, "gateway_url", None)
    save_artifact = not bool(getattr(args, "no_artifact", False))
    logs_root_raw = getattr(args, "logs_root", None)
    logs_root = Path(logs_root_raw) if logs_root_raw else None

    session_id: str | None = None
    active_client: Any = None
    try:
        with sup_cls(url=gateway_url) as conn:
            with cli_cls(conn.url, token=conn.token) as client:
                active_client = client
                session = client.create_session(thread_id=args.thread_id)
                session_id = str(session["session_id"])
                result = client.run_research(
                    session_id,
                    question=args.question,
                    expert_mode=bool(args.expert),
                    provider=args.provider,
                    model=args.model,
                    save_artifact=save_artifact,
                    run_id=args.run_id,
                )
                if result.status == "cancelled":
                    print("Run cancelled.", file=sys.stderr)
                    return 130
                local_events, local_report = materialize_run_artifacts(
                    client,
                    result,
                    logs_root=logs_root,
                    save_artifact=save_artifact,
                )
    except KeyboardInterrupt:
        if active_client is not None and session_id is not None:
            try:
                active_client.cancel(session_id)
            except Exception:
                pass
        print("Interrupted by user.", file=sys.stderr)
        return 130
    except (GatewaySupervisorError, GatewayConnectionError) as exc:
        print(f"Gateway error: {exc}", file=sys.stderr)
        return 2
    except (GatewayRunError, ValueError) as exc:
        print(f"Run error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Unexpected error: {exc}", file=sys.stderr)
        return 1

    print(result.final_report)
    print(f"run_id: {result.run_id}")
    print(f"events_jsonl: {local_events}")
    if local_report:
        print(f"final_report_md: {local_report}")
    return 0


def run_chat(
    provider: str | None = None,
    model: str | None = None,
    *,
    gateway_url: str | None = None,
    is_remote: bool | None = None,
    supervisor_factory: Any = None,
) -> int:
    """启动全屏 Textual TUI，通过 GatewaySupervisor 接入 Gateway。"""
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass

    resolved_url, detected_remote = _resolve_target_gateway(gateway_url)
    effective_remote = detected_remote if is_remote is None else is_remote
    sup_cls = supervisor_factory or GatewaySupervisor

    try:
        with sup_cls(url=resolved_url) as conn:
            from engram.backend.app.tui import EngramTUI

            app = EngramTUI(
                gateway_url=conn.url,
                gateway_token=conn.token,
                provider=provider,
                model=model,
                is_remote_gateway=effective_remote,
            )
            app.run()
            return 0
    except (GatewaySupervisorError, GatewayConnectionError) as exc:
        print(f"Gateway error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
