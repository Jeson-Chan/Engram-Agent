from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Any, Sequence

from dotenv import load_dotenv

# 显式从项目根加载 .env——load_dotenv() 默认只查 CWD，从非项目根启动时
# ENGRAM_SKILL_* 等配置不进 env（CWD-relative），导致 skill 模块被误跳过。
# main.py 位于 engram/backend/app/cli/，parents[4] 即项目根。
_PROJECT_ROOT = Path(__file__).parents[4]
load_dotenv(_PROJECT_ROOT / ".env")

from prompt_toolkit import PromptSession
from prompt_toolkit.patch_stdout import patch_stdout
from prompt_toolkit.shortcuts import CompleteStyle
from prompt_toolkit.styles import Style
from rich.console import Console
from engram.backend.app.bootstrap import bootstrap_runtime, AppRuntime
from engram.backend.app.cli.banner import render_banner
from engram.backend.app.cli.command_completer import SlashCommandCompleter
from engram.backend.app.cli.commands import get_registry, handle_command
from engram.backend.app.cli.status_bar import build_bottom_toolbar
from engram.backend.app.cli.stream_handler import StreamRenderer
from engram.backend.app.services.stream_service import EngramStreamClient
from engram.backend.agents.intent import default_intent_tree
from engram.backend.agents.leader.agent import _resolve_actual_model_name
from engram.backend.agents.prompts import get_prompt_manager


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="engram")
    parser.add_argument("--provider", default=None)
    parser.add_argument("--model", default=None)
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
    run_parser.add_argument("--gateway-url", default=None, help="target gateway URL (defaults to ENGRAM_GATEWAY_URL or http://127.0.0.1:8000)")

    subparsers.add_parser("cli", help="traditional scrolling CLI (prompt_toolkit + rich)")

    args = parser.parse_args(argv)

    # init/doctor 是宿主机维护命令：不触发首启向导，.env 缺失也能运行
    if args.command == "init":
        from engram.backend.app.cli.init_cmd import run_init
        return run_init(_PROJECT_ROOT, force=args.force)

    if args.command == "doctor":
        from engram.backend.app.cli.doctor import run_doctor
        return run_doctor(_PROJECT_ROOT, as_json=args.json)

    if args.command == "run":
        import os
        from urllib.parse import urlparse

        from engram.backend.app.gateway.auth import is_loopback_host

        target_url = (
            args.gateway_url
            or os.environ.get("ENGRAM_GATEWAY_URL", "").strip()
            or "http://127.0.0.1:8000"
        )
        parsed_host = urlparse(target_url).hostname or "127.0.0.1"
        if is_loopback_host(parsed_host):
            from engram.backend.app.cli.setup_wizard import ensure_config
            if not ensure_config(_PROJECT_ROOT):
                return 1
            load_dotenv(_PROJECT_ROOT / ".env", override=True)
        return _run_via_gateway(args)

    # 首次启动配置向导：.env 不存在时引导用户配置（仅对话/研究入口）
    from engram.backend.app.cli.setup_wizard import ensure_config
    if not ensure_config(_PROJECT_ROOT):
        return 1
    load_dotenv(_PROJECT_ROOT / ".env", override=True)

    if args.command is None:
        return run_chat(provider=args.provider, model=args.model, legacy=False)

    if args.command == "cli":
        return run_chat(provider=args.provider, model=args.model, legacy=True)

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

    stdout/stderr 分离：
    - stdout 仅输出最终报告正文与 `run_id:`、`events_jsonl:`、`final_report_md:`；
    - 所有错误与诊断信息输出至 stderr。
    """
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
    except Exception as exc:  # noqa: BLE001
        print(f"Unexpected error: {exc}", file=sys.stderr)
        return 1

    print(result.final_report)
    print(f"run_id: {result.run_id}")
    print(f"events_jsonl: {local_events}")
    if local_report:
        print(f"final_report_md: {local_report}")
    return 0


def run_chat(provider: str | None = None, model: str | None = None, legacy: bool = False) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass
    # bootstrap 在 asyncio.run 之前（同步阶段），避免 MCP 的 asyncio.run 嵌套
    runtime = bootstrap_runtime(provider=provider, model=model)

    if not legacy:
        # 默认走 TUI 全屏应用（textual）
        from engram.backend.app.tui import EngramTUI
        app = EngramTUI(runtime=runtime, provider=provider, model=model)
        app.run()
        return 0

    return asyncio.run(_run_chat_async(runtime, provider, model))


def _build_stream_config(runtime: AppRuntime, run_context: Any, cli_state: dict[str, Any] | None = None) -> dict:
    """构建 graph config（stream 用，与 LeaderAgent.run 一致）。

    cli_state 非空时合并会话级运行参数（CLI/TUI 同一语义，主循环与 TUI 都传）：
    skill_override / max_loop_steps / reasoning_effort / context_window——
    合并规则单点在 gateway/stream_knobs.py（四处消费共享）。None = 纯基线。
    """
    from engram.backend.app.gateway.stream_knobs import (
        apply_stream_knobs,
        knobs_from_cli_state,
    )

    rc = run_context.config.runtime
    configurable: dict[str, Any] = {
        "expert_mode": rc.expert_mode,
        "run_id": run_context.run_id,
        "thread_id": run_context.thread_id,
        "journal": run_context.journal,
        "output_dir": str(run_context.output_dir),
        "plan_enabled": rc.plan_enabled,
        "timezone": rc.timezone,
        "model": _resolve_actual_model_name(runtime.capability_registry),
    }
    knob_loop = apply_stream_knobs(configurable, knobs_from_cli_state(cli_state))
    loop_steps = knob_loop if knob_loop else rc.max_loop_steps
    return {
        "configurable": configurable,
        "recursion_limit": loop_steps * rc.graph_node_multiplier,
    }


async def _run_chat_async(runtime: AppRuntime, provider: str | None, model: str | None) -> int:
    console = Console()
    # cli_state：主循环共享状态——mode/model 供 bottom_toolbar 显示，current_tokens/fraction/window
    # 由 renderer 收到 budget_update 事件时回填（见 stream_handler._update_budget）
    cli_state: dict[str, Any] = {
        "pending_expert_mode": None,
        "pending_mcp_reload": None,
        "skill_override": [],
        # runtime-knobs：会话级运行参数（None = 配置默认；/rounds /effort /window 设置）
        "max_loop_steps": None,
        "reasoning_effort": None,
        "context_window": None,
        "mode": "expert" if runtime.config.runtime.expert_mode else "default",
        "model": _resolve_actual_model_name(runtime.capability_registry),
        "current_tokens": 0,
        "current_fraction": 0.0,
        "current_window": 0,
    }
    # skill_provider：惰性取当前 runtime 的 active skill 名（闭包读最新 runtime，
    # switch/reload 后 runtime 重绑定，闭包见新值）。供 /skill <name> 补全。
    def _skill_names_provider():
        mgr = getattr(runtime, "skill_manager", None)
        if mgr is None:
            return []
        return [s["name"] for s in mgr.list_skills()]

    # provider_provider：/model <provider> 参数补全（可用 provider 名单）。
    def _provider_names_provider():
        from engram.backend.agents.config.provider_config import (
            discover_available_providers,
        )
        return [p.provider for p in discover_available_providers()]

    session: PromptSession = PromptSession(
        completer=SlashCommandCompleter(
            get_registry(),
            skill_provider=_skill_names_provider,
            provider_provider=_provider_names_provider,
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
    renderer = StreamRenderer(console=console, cli_state=cli_state)

    def _print_status() -> None:
        mode_label = "expert" if runtime.config.runtime.expert_mode else "default"
        model_name = _resolve_actual_model_name(runtime.capability_registry)
        console.print(f"[dim]Engram v1.0.0 | mode: {mode_label} | {model_name} | thread: {runtime.thread_id[:20]}[/dim]")

    def _print_welcome() -> None:
        """硬编码开场白（从 prompts/system/cli/welcome.md 加载），不调 LLM。"""
        mode_label = "expert" if runtime.config.runtime.expert_mode else "default"
        model_name = _resolve_actual_model_name(runtime.capability_registry)
        try:
            welcome = get_prompt_manager().load(
                "cli", "welcome",
                mode_label=mode_label, model_name=model_name, thread_id=runtime.thread_id[:20],
            )
            console.print(welcome)
        except Exception:
            # welcome.md 加载失败时 fallback 简短文本
            console.print(f"[bold]你好，我是 Engram。[/bold] mode: {mode_label}")
            console.print("[dim]/report 生成报告 | /expert 深度研究 | /default 轻量对话 | /help 全部命令[/dim]\n")

    def _handle_report_intent(intent: Any, rt: Any) -> bool:
        """报告意图 handler：触发报告合成。"""
        topic = intent.payload.get("topic") if intent.payload else None
        _trigger_report(topic, rt, console)
        return True

    def _trigger_report(topic: str | None, rt: AppRuntime, con: Console) -> None:
        """default 模式手动触发报告：调 reporting 服务 + rich Markdown 输出。

        报告生成逻辑（graph.get_state + reporter + artifact）在 agents/reporting 层，
        CLI 仅负责 presentation（expert 提示 + Markdown 渲染）。
        """
        if rt.config.runtime.expert_mode:
            con.print("[yellow]expert 模式已自动生成报告，无需手动触发。[/yellow]\n")
            return
        try:
            from engram.backend.agents.reporting import generate_report_from_thread
            result = generate_report_from_thread(runtime=rt, topic=topic)
        except Exception as exc:
            con.print(f"[red]✗ 报告生成失败: {exc}[/red]\n")
            return
        from rich.markdown import Markdown
        con.print(Markdown(result.final_report))
        if result.artifact_path:
            con.print(f"[dim]report saved: {result.artifact_path}[/dim]\n")
        else:
            con.print()

    intent_tree = default_intent_tree(report_handler=_handle_report_intent)

    provider_label = provider or "default"
    console.print(render_banner("ENGRAM"))
    # MCP 工具数量徽标——从 runtime 真实统计已加载的 MCP 工具
    try:
        from engram.backend.agents.agent_tools.mcp_metadata import count_mcp_tools

        mcp_count = count_mcp_tools(runtime)
        console.print(f"[green]●[/green] {mcp_count} MCP tools loaded\n")
    except Exception:
        # 工具加载失败不阻塞 CLI 启动
        pass
    _print_welcome()
    for warn in getattr(runtime, "startup_warnings", ()) or ():
        console.print(f"[yellow]⚠ {warn}[/yellow]")
    console.print()

    # 主循环
    while True:
        try:
            with patch_stdout():
                user_input = await session.prompt_async("> ")
        except (EOFError, KeyboardInterrupt):
            # Ctrl+C / Ctrl+D 输入时退出进程
            console.print()
            return 0

        prompt = user_input.strip()
        if prompt in {"/exit", "/quit"}:
            return 0
        if not prompt:
            continue
        if prompt.startswith("/"):
            should_exit = handle_command(prompt, console, renderer, cli_state, runtime)
            if should_exit:
                return 0

            # /expert /default 切换：下轮重建 agent（复用 thread_id + checkpointer state）
            pending = cli_state.get("pending_expert_mode")
            if pending is not None:
                runtime = runtime.switch_expert_mode(expert_mode=pending)
                cli_state["pending_expert_mode"] = None
                # 同步 bottom_toolbar 显示的 mode/model
                cli_state["mode"] = "expert" if pending else "default"
                cli_state["model"] = _resolve_actual_model_name(runtime.capability_registry)
                _print_status()
                label = "expert" if pending else "default"
                console.print(f"[green]Switched to {label} mode[/green]\n")

            # /report 命令：触发报告合成
            pending_report = cli_state.get("pending_report")
            if pending_report is not None:
                cli_state["pending_report"] = None
                _trigger_report(pending_report, runtime, console)

            # /mcp reload 命令：重建 leader_agent graph（复用 reload_mcp_tools）
            if cli_state.get("pending_mcp_reload"):
                cli_state["pending_mcp_reload"] = None
                runtime = runtime.reload_mcp_tools()
                from engram.backend.agents.agent_tools.mcp_metadata import count_mcp_tools

                mcp_count = count_mcp_tools(runtime)
                console.print(f"[green]MCP tools reloaded ({mcp_count} MCP tools)[/green]\n")

            # /model <provider> [model] 命令：热切换 LLM（重建 model+registry+leader_agent，保留 thread）
            pending_model = cli_state.get("pending_model_switch")
            if pending_model is not None:
                cli_state["pending_model_switch"] = None
                provider, model = pending_model
                try:
                    runtime = runtime.switch_model(provider=provider, model=model)
                    cli_state["model"] = _resolve_actual_model_name(runtime.capability_registry)
                    _print_status()
                    console.print(f"[green]Switched to {provider}/{model or 'default'}[/green]\n")
                except Exception as exc:
                    console.print(f"[red]Model switch failed: {exc}[/red]\n")
            continue

        # 用户输入卡片化回显（/命令不套卡片——它们是系统操作，不是对话）
        renderer.render_user_input(prompt)

        # 意图识别（graph 之前）：命中则不进 graph
        if intent_tree.detect_and_dispatch(prompt, runtime):
            continue

        # 流式研究
        try:
            ctx = runtime.run_manager.create_run(
                thread_id=runtime.thread_id,
                user_id="default-user",
                run_id=None,
                model_name=runtime.researcher_model_name,
                thread_dir=runtime.thread_dir,
            )
            runtime.run_manager.mark_running(ctx.run_id)
            config = _build_stream_config(runtime, ctx, cli_state)
            client = EngramStreamClient(graph=runtime.leader_agent.graph, config=config)

            # 注入 round 起始时间 + 模型名，供 _render_done 输出耗时尾行
            import time as _time
            renderer.state["round_t0"] = _time.monotonic()
            renderer.state["model"] = _resolve_actual_model_name(runtime.capability_registry)

            async for event in client.stream(prompt):
                renderer.render(event)

            runtime.run_manager.mark_success(ctx.run_id)
            console.print(f"\n[dim]run_id: {ctx.run_id} | events: {ctx.events_path}[/dim]\n")
        except (KeyboardInterrupt, asyncio.CancelledError):
            console.print("\n[yellow]⚠ Interrupted[/yellow]\n")
            runtime.run_manager.mark_failed(ctx.run_id, "interrupted")
            continue
        except Exception as exc:
            renderer._stop_spinner()
            console.print(f"\n[red]✗ Error: {exc}[/red]\n")
            runtime.run_manager.mark_failed(ctx.run_id, str(exc))
            continue


if __name__ == "__main__":
    raise SystemExit(main())
