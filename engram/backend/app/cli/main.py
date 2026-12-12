from __future__ import annotations

import argparse
import asyncio
import os
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from dotenv import load_dotenv
from prompt_toolkit import PromptSession
from prompt_toolkit.patch_stdout import patch_stdout
from prompt_toolkit.shortcuts import CompleteStyle
from prompt_toolkit.styles import Style
from rich.console import Console
from rich.markdown import Markdown

from engram.backend.agents.intent import default_intent_tree
from engram.backend.agents.prompts import get_prompt_manager
from engram.backend.app.cli.banner import render_banner
from engram.backend.app.cli.command_completer import SlashCommandCompleter
from engram.backend.app.cli.commands import (
    build_report_summary_panel,
    get_registry,
    handle_command,
    parse_report_arg,
)
from engram.backend.app.cli.status_bar import build_bottom_toolbar
from engram.backend.app.cli.stream_handler import StreamRenderer
from engram.backend.app.client.gateway_client import (
    AsyncGatewayClient,
    GatewayClient,
    GatewayClientError,
    GatewayConnectionError,
    GatewayRunError,
    GatewayStreamIncompleteError,
    materialize_run_artifacts,
    sse_frame_to_stream_event,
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

    cli_parser = subparsers.add_parser("cli", help="traditional scrolling CLI (prompt_toolkit + rich)")
    cli_parser.add_argument("--gateway-url", default=argparse.SUPPRESS, help="target gateway URL")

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
            legacy=False,
            gateway_url=target_url,
            is_remote=is_remote,
        )

    if args.command == "cli":
        return run_chat(
            provider=args.provider,
            model=args.model,
            legacy=True,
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
    legacy: bool = False,
    *,
    gateway_url: str | None = None,
    is_remote: bool | None = None,
    supervisor_factory: Any = None,
    client_factory: Any = None,
    async_client_factory: Any = None,
) -> int:
    """启动 TUI（默认）或交互式滚动 CLI，全部通过 GatewaySupervisor 接入 Gateway。"""
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass

    resolved_url, detected_remote = _resolve_target_gateway(gateway_url)
    effective_remote = detected_remote if is_remote is None else is_remote
    sup_cls = supervisor_factory or GatewaySupervisor

    try:
        with sup_cls(url=resolved_url) as conn:
            if not legacy:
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

            return asyncio.run(
                _run_chat_async(
                    gateway_url=conn.url,
                    gateway_token=conn.token,
                    provider=provider,
                    model=model,
                    is_remote=effective_remote,
                    client_factory=client_factory,
                    async_client_factory=async_client_factory,
                )
            )
    except (GatewaySupervisorError, GatewayConnectionError) as exc:
        print(f"Gateway error: {exc}", file=sys.stderr)
        return 2


async def _run_chat_async(
    *,
    gateway_url: str,
    gateway_token: str | None,
    provider: str | None,
    model: str | None,
    is_remote: bool = False,
    client_factory: Any = None,
    async_client_factory: Any = None,
    input_fn: Any = None,
    console: Console | None = None,
) -> int:
    con = console or Console()
    sync_cls = client_factory or GatewayClient
    async_cls = async_client_factory or AsyncGatewayClient

    sync_client = sync_cls(gateway_url, token=gateway_token)
    async_client = async_cls(gateway_url, token=gateway_token)

    try:
        status_data: dict[str, Any] = {}
        try:
            status_data = await async_client.status()
        except GatewayClientError as exc:
            con.print(f"[red]Gateway status failed: {exc}[/red]")
            return 2

        session_rec = await async_client.create_session(metadata={"title": "CLI Session"})
        session_id = str(session_rec["session_id"])
        thread_id = str(session_rec.get("thread_id") or "")

        active_provider = provider or status_data.get("provider") or ""
        active_model = model or status_data.get("model") or "?"
        active_mode = "expert" if status_data.get("mode") == "expert" else "default"

        cli_state: dict[str, Any] = {
            "pending_expert_mode": None,
            "pending_report": None,
            "pending_mcp_reload": None,
            "pending_model_switch": None,
            "skill_override": [],
            "max_loop_steps": None,
            "reasoning_effort": None,
            "context_window": None,
            "default_max_loop_steps": int(status_data.get("default_max_loop_steps") or 20),
            "subagent_policy": "auto",
            "mode": active_mode,
            "model": active_model,
            "provider": active_provider,
            "current_tokens": 0,
            "current_fraction": 0.0,
            "current_window": int(status_data.get("context_window") or 128000),
            "skills": list(status_data.get("skills") or []),
            "available_models": list(status_data.get("models") or []),
            "tools": list(status_data.get("tools") or []),
            "session_id": session_id,
            "thread_id": thread_id,
            "user_id": "default-user",
        }

        def _skill_names_provider() -> list[str]:
            return [
                str(s["name"])
                for s in (cli_state.get("skills") or [])
                if isinstance(s, dict) and s.get("name")
            ]

        def _provider_names_provider() -> list[str]:
            return [
                str(m["provider"])
                for m in (cli_state.get("available_models") or [])
                if isinstance(m, dict) and m.get("provider")
            ]

        prompt_session: PromptSession | None = None
        if input_fn is None:
            prompt_session = PromptSession(
                completer=SlashCommandCompleter(
                    get_registry(),
                    skill_provider=_skill_names_provider,
                    provider_provider=_provider_names_provider,
                    mode_provider=lambda: str(cli_state.get("mode", "default")),
                ),
                complete_while_typing=True,
                complete_style=CompleteStyle.COLUMN,
                bottom_toolbar=lambda: build_bottom_toolbar(cli_state),
                style=Style([
                    ("completion-menu.completion.current", "bg:#6A5ACD fg:#ffffff"),
                    ("completion-menu.completion", "bg:#2b2b2b fg:#aaaaaa"),
                    ("bottom-toolbar", "bg:#2b2b2b fg:#aaaaaa"),
                ]),
            )
        renderer = StreamRenderer(console=con, cli_state=cli_state)

        def _print_status() -> None:
            con.print(
                f"[dim]Engram v1.0.0 | mode: {cli_state['mode']} | {cli_state['model']} "
                f"| session: {session_id[:12]} | thread: {thread_id[:20]}[/dim]"
            )

        def _print_welcome() -> None:
            try:
                welcome = get_prompt_manager().load(
                    "cli", "welcome",
                    mode_label=cli_state["mode"],
                    model_name=cli_state["model"],
                    thread_id=thread_id[:20],
                )
                con.print(welcome)
            except Exception:
                con.print(f"[bold]你好，我是 Engram。[/bold] mode: {cli_state['mode']}")
                con.print("[dim]/report 生成报告 | /expert 深度研究 | /default 轻量对话 | /help 全部命令[/dim]\n")

        async def _trigger_report(pending: str | dict[str, Any] | None) -> None:
            if cli_state["mode"] == "expert":
                con.print("[yellow]expert 模式已自动生成报告，无需手动触发。[/yellow]\n")
                return
            topic, full = parse_report_arg(pending)
            try:
                res = await async_client.generate_report(session_id, topic=topic or None)
            except Exception as exc:
                con.print(f"[red]✗ 报告生成失败: {exc}[/red]\n")
                return
            report_text = str(res.get("final_report") or "")
            cli_state["_last_report_markdown"] = report_text
            cli_state["_last_report_unexpanded"] = (not full) and bool(report_text)
            if full:
                if report_text:
                    con.print(Markdown(report_text))
                if res.get("artifact_path"):
                    con.print(f"[dim]report saved: {res['artifact_path']}[/dim]\n")
                else:
                    con.print()
            else:
                con.print(
                    build_report_summary_panel(res, topic=topic, final_report=report_text)
                )
                con.print()

        def _handle_report_intent(intent: Any, _rt: Any) -> bool:
            topic = intent.payload.get("topic", "") if getattr(intent, "payload", None) else ""
            cli_state["pending_report"] = topic or ""
            return True

        intent_tree = default_intent_tree(report_handler=_handle_report_intent)

        async def _execute_turn(
            prompt_text: str,
            *,
            subagent_dispatch: dict[str, Any] | None = None,
            specialist_override: str | None = None,
            expert_mode_override: bool | None = None,
        ) -> None:
            renderer.render_user_input(prompt_text)

            run_id: str | None = None
            events_path: str | None = None
            try:
                renderer.state["round_t0"] = time.monotonic()
                renderer.state["model"] = cli_state["model"]
                is_expert = (
                    bool(expert_mode_override)
                    if expert_mode_override is not None
                    else (cli_state["mode"] == "expert")
                )
                endpoint = "research" if is_expert else "chat"
                effective_dispatch = subagent_dispatch
                if effective_dispatch is None and is_expert and not specialist_override:
                    policy = cli_state.get("subagent_policy", "auto")
                    if isinstance(policy, int) and not isinstance(policy, bool):
                        effective_dispatch = {
                            "mode": "count",
                            "count": policy,
                            "explicit": False,
                        }

                async for frame in async_client.stream_execution(
                    session_id,
                    message=prompt_text,
                    endpoint=endpoint,
                    expert_mode=is_expert,
                    provider=provider,
                    model=model,
                    skill_override=list(cli_state.get("skill_override") or []) or None,
                    max_loop_steps=cli_state.get("max_loop_steps"),
                    reasoning_effort=cli_state.get("reasoning_effort"),
                    context_window=cli_state.get("context_window"),
                    subagent_dispatch=effective_dispatch,
                    specialist_override=specialist_override,
                ):
                    if frame.event == "run_started":
                        run_id = str(frame.data.get("run_id") or run_id or "")
                        if frame.data.get("events_path"):
                            events_path = str(frame.data["events_path"])
                        continue
                    if frame.event == "buffer_truncated":
                        renderer._stop_spinner()
                        con.print(
                            "\n[yellow]⚠ 事件流缓冲已裁剪，正在从网关消息与 Run 快照刷新最新状态...[/yellow]"
                        )
                        try:
                            runs = await async_client.get_runs(session_id)
                            if runs:
                                latest = runs[0]
                                con.print(
                                    f"[dim]最新 Run：{latest.get('run_id', '?')} ({latest.get('status', '?')})[/dim]"
                                )
                            msgs = await async_client.get_messages(session_id)
                            last_ai = next(
                                (
                                    m
                                    for m in reversed(msgs)
                                    if str(m.get("role", "")).lower() in ("assistant", "ai")
                                    and m.get("content")
                                ),
                                None,
                            )
                            if last_ai is not None:
                                con.print(Markdown(str(last_ai["content"])))
                        except Exception as snap_exc:
                            con.print(f"[dim]快照刷新失败：{snap_exc}[/dim]")
                        con.print()
                        break
                    if frame.event == "cancelled":
                        renderer._stop_spinner()
                        con.print("\n[yellow]⚠ Run cancelled[/yellow]\n")
                        break
                    if frame.event == "done" and frame.data.get("events_path"):
                        events_path = str(frame.data["events_path"])
                    renderer.render(sse_frame_to_stream_event(frame))

                if run_id:
                    ev_part = f" | events: {events_path}" if events_path else ""
                    con.print(f"\n[dim]run_id: {run_id}{ev_part}[/dim]\n")
            except (KeyboardInterrupt, asyncio.CancelledError):
                renderer._stop_spinner()
                try:
                    await async_client.cancel(session_id)
                except Exception:
                    pass
                con.print("\n[yellow]⚠ Interrupted[/yellow]\n")
            except GatewayStreamIncompleteError as exc:
                renderer._stop_spinner()
                con.print(f"\n[yellow]⚠ Stream incomplete: {exc}[/yellow]\n")
            except Exception as exc:
                renderer._stop_spinner()
                con.print(f"\n[red]✗ Error: {exc}[/red]\n")

        con.print(render_banner("ENGRAM"))
        mcp_count = int(status_data.get("mcp_tool_count") or 0)
        con.print(f"[green]●[/green] {mcp_count} MCP tools loaded (gateway: {gateway_url})\n")
        _print_welcome()
        for warn in status_data.get("startup_warnings") or []:
            con.print(f"[yellow]⚠ {warn}[/yellow]")
        con.print()

        while True:
            try:
                if input_fn is not None:
                    user_input = await input_fn()
                else:
                    assert prompt_session is not None
                    with patch_stdout():
                        user_input = await prompt_session.prompt_async("> ")
            except (EOFError, KeyboardInterrupt):
                con.print()
                return 0

            prompt = user_input.strip()
            if prompt in {"/exit", "/quit"}:
                return 0
            if not prompt:
                continue

            if prompt.startswith("/"):
                should_exit = await asyncio.to_thread(
                    handle_command,
                    prompt,
                    con,
                    renderer,
                    cli_state,
                    sync_client,
                    session_id=session_id,
                    thread_id=thread_id,
                    is_remote_gateway=is_remote,
                )
                if should_exit:
                    return 0

                pending = cli_state.get("pending_expert_mode")
                if pending is not None:
                    cli_state["pending_expert_mode"] = None
                    cli_state["mode"] = "expert" if pending else "default"
                    if not pending:
                        cli_state["subagent_policy"] = "auto"
                    _print_status()
                    con.print(f"[green]Switched to {cli_state['mode']} mode[/green]\n")

                pending_report = cli_state.get("pending_report")
                if pending_report is not None:
                    cli_state["pending_report"] = None
                    await _trigger_report(pending_report)

                if cli_state.get("pending_mcp_reload"):
                    cli_state["pending_mcp_reload"] = None
                    try:
                        rel = await async_client.reload_mcp()
                        con.print(
                            f"[green]MCP tools reloaded ({rel.get('mcp_tool_count', 0)} MCP tools)[/green]\n"
                        )
                    except Exception as exc:
                        con.print(f"[red]MCP reload failed: {exc}[/red]\n")

                pending_model = cli_state.get("pending_model_switch")
                if pending_model is not None:
                    cli_state["pending_model_switch"] = None
                    new_prov, new_mod = pending_model
                    provider = new_prov
                    model = new_mod
                    cli_state["provider"] = new_prov or ""
                    if new_mod:
                        cli_state["model"] = new_mod
                    _print_status()
                    con.print(f"[green]Switched to {new_prov}/{new_mod or 'default'}[/green]\n")

                pending_dispatch = cli_state.pop("pending_dispatch", None)
                if isinstance(pending_dispatch, dict) and pending_dispatch.get("query"):
                    await _execute_turn(
                        str(pending_dispatch["query"]),
                        subagent_dispatch=pending_dispatch.get("subagent_dispatch"),
                        specialist_override=pending_dispatch.get("specialist_override"),
                        expert_mode_override=pending_dispatch.get("expert_mode"),
                    )
                continue

            if intent_tree.detect_and_dispatch(prompt, None):
                renderer.render_user_input(prompt)
                pending_report = cli_state.get("pending_report")
                if pending_report is not None:
                    cli_state["pending_report"] = None
                    await _trigger_report(pending_report)
                continue

            await _execute_turn(prompt)
    finally:
        try:
            sync_client.close()
        except Exception:
            pass
        try:
            await async_client.aclose()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
