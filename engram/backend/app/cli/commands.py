"""commands — CLI/TUI 共享斜杠命令系统（Phase 4 Gateway-First）。

退出统一走 Ctrl+C；清屏统一走 Ctrl+L；命令发现唯一入口为 /help。
命令以 / 开头，``handle_command`` 从 ``CommandRegistry`` 查 handler 分发。
返回 True 表示退出，False 继续循环。

Phase 4 起全部运行时查询与变更命令均经由 Gateway 客户端与会话级 ``state`` 生效，
不再依赖客户端进程内 ``AppRuntime``。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from rich.console import Console

from engram.backend.app.cli.registry import CommandRegistry, CommandSpec


@dataclass
class CommandContext:
    """单次命令调用的上下文——基于 Gateway 客户端与会话状态。"""

    console: Console
    renderer: Any
    state: dict[str, Any]
    gateway: Any
    arg: str
    session_id: str | None = None
    thread_id: str | None = None
    is_remote_gateway: bool = False


def _gw_status(ctx: CommandContext) -> dict[str, Any] | None:
    if ctx.gateway is None or not hasattr(ctx.gateway, "status"):
        return None
    try:
        return ctx.gateway.status()
    except Exception:
        return None


def _gw_runs(ctx: CommandContext, session_id: str) -> list[dict[str, Any]]:
    if ctx.gateway is None:
        return []
    fn = getattr(ctx.gateway, "runs", None) or getattr(ctx.gateway, "get_runs", None)
    if fn is None:
        return []
    try:
        res = fn(session_id)
        return list(res) if isinstance(res, list) else []
    except Exception:
        return []


# ---- handler 函数（签名统一为 ctx → bool | None） ----


def _cmd_help(ctx: CommandContext) -> None:
    ctx.console.print("[bold]Available commands:[/bold]")
    for spec in _registry.list_all():
        ctx.console.print(f"  [cyan]{spec.name}[/cyan]     {spec.description}")
    ctx.console.print("[bold]Keyboard shortcuts (TUI):[/bold]")
    ctx.console.print(
        "  [cyan]Ctrl+K[/cyan]     会话切换 / 新建会话\n"
        "  [cyan]Ctrl+O[/cyan]     Run 时间线（运行历史 + 事件）\n"
        "  [cyan]Ctrl+G[/cyan]     Memory 面板（统计 + 记忆列表）\n"
        "  [cyan]Ctrl+U[/cyan]     Inspector（模型/模式/能力 + Context 预算）\n"
        "  [cyan]Ctrl+N[/cyan]     MCP 面板\n"
        "  [cyan]Ctrl+B[/cyan]     设置面板（本机 .env API Key 等）\n"
        "  [cyan]Ctrl+L[/cyan]     清屏\n"
        "  [cyan]Esc[/cyan]       关闭弹层（任何焦点）/ 运行中=中断\n"
        "  [cyan]Ctrl+C[/cyan]     退出"
    )


def _cmd_expert(ctx: CommandContext) -> None:
    ctx.state["pending_expert_mode"] = True
    ctx.console.print("[green]Mode will switch to expert next round[/green]")


def _cmd_default(ctx: CommandContext) -> None:
    ctx.state["pending_expert_mode"] = False
    ctx.console.print("[green]Mode will switch to default next round[/green]")


def _cmd_report(ctx: CommandContext) -> None:
    """标记 pending_report，由 TUI/CLI 调用 Gateway POST /sessions/{id}/report。"""
    ctx.state["pending_report"] = ctx.arg.strip()


def _cmd_exit(ctx: CommandContext) -> bool:
    return True


def _cmd_guide(ctx: CommandContext) -> None:
    """/guide：本机 .env 分步配置向导（绝不写入远端 Gateway）。"""
    if ctx.is_remote_gateway:
        ctx.console.print(
            "[yellow]提示：当前连接远端 Gateway；/guide 仅修改本机 .env，不会变更远端服务端配置。[/yellow]"
        )
    ctx.state["pending_guide"] = True
    ctx.console.print(
        "[green]/guide 向导将在对话区上方打开（TUI）。[/green]"
        "[dim]（传统滚动 CLI 请运行 engram init 完成配置引导）[/dim]"
    )


def _cmd_expand(ctx: CommandContext) -> None:
    ctx.renderer.expand_last_round()


def _cmd_thinking(ctx: CommandContext) -> None:
    if ctx.arg == "off":
        ctx.renderer.state["thinking_enabled"] = False
        ctx.console.print("[green]Thinking display off[/green]")
    elif ctx.arg == "on":
        ctx.renderer.state["thinking_enabled"] = True
        ctx.console.print("[green]Thinking display on[/green]")
    else:
        current = "on" if ctx.renderer.state["thinking_enabled"] else "off"
        ctx.console.print(f"[yellow]Usage: /thinking on|off (current: {current})[/yellow]")


def _cmd_tools(ctx: CommandContext) -> None:
    status = _gw_status(ctx)
    tools: list[dict[str, Any]] = []
    if status is not None and isinstance(status.get("tools"), list):
        tools = list(status["tools"])
        ctx.state["tools"] = tools
    elif isinstance(ctx.state.get("tools"), list):
        tools = list(ctx.state["tools"])
    elif ctx.gateway is None:
        ctx.console.print("[red]Gateway not connected — cannot list tools[/red]")
        return

    if not tools:
        ctx.console.print("[dim]No tools reported by gateway[/dim]")
        return
    ctx.console.print("[bold]Available tools:[/bold]")
    for t in tools:
        name = str(t.get("name", "?"))
        tag = " [green](mcp)[/green]" if t.get("source") == "mcp" else ""
        ctx.console.print(f"  [cyan]{name}[/cyan]{tag}")


def _cmd_model(ctx: CommandContext) -> None:
    arg = ctx.arg.strip()
    status = _gw_status(ctx)
    available_models: list[dict[str, Any]] = []
    if status is not None and isinstance(status.get("models"), list):
        available_models = list(status["models"])
        ctx.state["available_models"] = available_models
    elif isinstance(ctx.state.get("available_models"), list):
        available_models = list(ctx.state["available_models"])

    if not arg:
        cur_model = ctx.state.get("model") or (status.get("model") if status else None) or "?"
        cur_provider = ctx.state.get("provider") or (status.get("provider") if status else None) or ""
        label = f"{cur_provider}/{cur_model}" if cur_provider else str(cur_model)
        ctx.console.print(f"[bold]Model routing:[/bold] [cyan]{label}[/cyan]")
        if available_models:
            names = ", ".join(str(m.get("provider", "")) for m in available_models if m.get("provider"))
            if names:
                ctx.console.print(f"[dim]Available providers: {names}[/dim]")
        return

    parts = arg.split(maxsplit=1)
    provider = parts[0]
    model = parts[1].strip() if len(parts) > 1 else None

    matched = next((m for m in available_models if m.get("provider") == provider), None)
    if available_models and matched is None and provider != "fake":
        known = ", ".join(str(m.get("provider", "")) for m in available_models if m.get("provider"))
        ctx.console.print(
            f"[red]Provider '{provider}' not configured on gateway[/red] "
            f"[dim](available: {known or 'none'})[/dim]"
        )
        return

    model_label = model or (matched.get("model") if matched else None) or "default"
    ctx.state["pending_model_switch"] = (provider, model)
    ctx.console.print(f"[green]Model will switch to {provider}/{model_label} next round[/green]")


def _cmd_thread(ctx: CommandContext) -> None:
    sid = ctx.session_id or ctx.state.get("session_id") or "(unregistered)"
    tid = ctx.thread_id or ctx.state.get("thread_id") or "(none)"
    ctx.console.print(f"[bold]Session ID:[/bold] [cyan]{sid}[/cyan]")
    ctx.console.print(f"[bold]Thread ID:[/bold] [cyan]{tid}[/cyan]")
    if ctx.session_id:
        runs = _gw_runs(ctx, ctx.session_id)
        if runs:
            ctx.console.print("[bold]Recent runs:[/bold]")
            for r in runs[-5:]:
                rid = r.get("run_id", "?")
                st = r.get("status", "?")
                ctx.console.print(f"  [dim]{rid} ({st})[/dim]")


def _cmd_prompt(ctx: CommandContext) -> None:
    """Prompt 管理命令：/prompt list | /prompt show <cat/name> | /prompt reload（本机模板）"""
    from engram.backend.agents.prompts import get_prompt_manager

    if ctx.is_remote_gateway:
        ctx.console.print("[dim]提示：/prompt 显示与重载本机模板目录（远端网关使用服务端模板）。[/dim]")
    pm = get_prompt_manager()
    arg = ctx.arg
    if not arg or arg == "list":
        prompts = pm.list_prompts()
        if not prompts:
            ctx.console.print("[dim]No prompts found[/dim]")
            return
        ctx.console.print("[bold]Available prompts:[/bold]")
        for p in prompts:
            _text, source = pm.load_raw(p.split("/")[0], p.split("/")[1])
            tag = "[green](user)[/green]" if source == "user" else "[dim](system)[/dim]"
            ctx.console.print(f"  [cyan]{p}[/cyan] {tag}")
        return

    parts = arg.split(maxsplit=1)
    if parts[0] == "show" and len(parts) > 1:
        ref = parts[1].strip()
        if "/" not in ref:
            ctx.console.print("[yellow]Usage: /prompt show <category/name>[/yellow]")
            return
        cat, name = ref.split("/", 1)
        try:
            text, source = pm.load_raw(cat, name)
            tag = f"[green][{source}][/green]" if source == "user" else f"[dim][{source}][/dim]"
            ctx.console.print(f"{tag} [cyan]{cat}/{name}[/cyan]:")
            ctx.console.print(text)
        except FileNotFoundError:
            ctx.console.print(f"[red]Prompt not found: {ref}[/red]")
        return

    if parts[0] == "reload":
        pm.clear_cache()
        ctx.console.print("[green]Prompt cache cleared — next load reads from .md files[/green]")
        return

    ctx.console.print("[yellow]Usage: /prompt list | /prompt show <cat/name> | /prompt reload[/yellow]")


_REMOVED_SKILL_SUBS = frozenset({
    "enable", "disable", "install", "search", "health", "history", "eval-history", "capture",
})


def _skill_usage_text(state: dict[str, Any]) -> str:
    cur = state.get("skill_override") or []
    cur_label = ",".join(cur) if cur else "(none)"
    return (
        "[yellow]Usage: /skill <name>（激活）| /skill off | "
        "/skill list [query] | /skill evolve [<name>|new [name] <pattern>] | "
        f"/skill info [name]  (current override: {cur_label})[/yellow]"
    )


def _cmd_skill(ctx: CommandContext) -> None:
    """Skill 命令：list [query] | <name> | off | evolve [<name>|new [name] <pattern>] | info [name]。"""
    arg = ctx.arg.strip()
    if not arg:
        ctx.console.print(_skill_usage_text(ctx.state))
        return

    parts = arg.split(maxsplit=1)
    sub = parts[0]
    rest = parts[1].strip() if len(parts) > 1 else ""

    if sub in _REMOVED_SKILL_SUBS:
        ctx.console.print(_skill_usage_text(ctx.state))
        return

    if arg == "off":
        ctx.state["skill_override"] = []
        ctx.console.print("[green]Skill override cleared (agent may auto-select)[/green]")
        return

    if ctx.gateway is None:
        ctx.console.print("[red]Gateway not connected — Skill commands unavailable[/red]")
        return

    if sub == "list":
        try:
            data = ctx.gateway.list_skills(q=rest or None)
        except Exception as exc:
            ctx.console.print(f"[red]Failed to list skills: {exc}[/red]")
            return
        if data is None:
            ctx.console.print("[red]Gateway unreachable — failed to list skills[/red]")
            return
        if not data.get("enabled", True):
            ctx.console.print("[dim]Skill module not enabled[/dim]")
            return
        skills = list(data.get("skills") or [])
        if not rest:
            if not skills:
                ctx.console.print("[dim]No skills registered[/dim]")
                return
            override = set(ctx.state.get("skill_override") or [])
            ctx.console.print("[bold]Skills:[/bold]")
            for s in skills:
                mark = " [green]● override[/green]" if s["name"] in override else ""
                desc = " ".join((s.get("description") or "").split())
                if desc:
                    ctx.console.print(f"  [cyan]{s['name']}[/cyan]{mark} [dim]— {desc}[/dim]")
                else:
                    ctx.console.print(f"  [cyan]{s['name']}[/cyan]{mark}")
            return

        if not skills:
            ctx.console.print(f"[dim]No skills matching '{rest}'[/dim]")
            return
        ctx.console.print(f"[bold]Skills matching '{rest}':[/bold]")
        for m in skills:
            desc = " ".join((m.get("description") or "").split())
            if desc:
                ctx.console.print(f"  [cyan]{m['name']}[/cyan] [dim]— {desc}[/dim]")
            else:
                ctx.console.print(f"  [cyan]{m['name']}[/cyan]")
        return

    if sub == "evolve":
        if not rest:
            try:
                res = ctx.gateway.evolve_skills(mode="cycle")
            except Exception as exc:
                ctx.console.print(f"[red]Evolution cycle failed: {exc}[/red]")
                return
            records = list(res.get("records") or [])
            if not records:
                ctx.console.print("[dim]Evolution cycle finished: no skills triggered[/dim]")
            else:
                ctx.console.print(f"[green]Evolution cycle finished: {len(records)} processed[/green]")
                for rec in records:
                    ctx.console.print(
                        f"  [cyan]{rec['skill_name']}[/cyan] type={rec['evolution_type']} "
                        f"score={float(rec['eval_score']):.2f} decision={rec['gate_decision']}"
                    )
            return

        new_parts = rest.split(maxsplit=1)
        if new_parts[0] == "new":
            payload = new_parts[1].strip() if len(new_parts) > 1 else ""
            if not payload:
                ctx.console.print("[yellow]Usage: /skill evolve new [name] <pattern>[/yellow]")
                return
            tokens = payload.split(maxsplit=1)
            if len(tokens) == 2 and re.fullmatch(r"[a-z0-9-]+", tokens[0]):
                cap_name, pattern = tokens[0], tokens[1].strip()
            else:
                cap_name, pattern = "", payload
            try:
                rec = ctx.gateway.evolve_skills(
                    mode="capture", skill_name=cap_name or None, pattern=pattern
                )
            except Exception as exc:
                ctx.console.print(f"[red]Capture failed: {exc}[/red]")
                return
            if rec.get("accepted"):
                ctx.console.print(
                    f"[green]Captured '{rec['skill_name']}'[/green] "
                    f"score={float(rec['eval_score']):.2f} decision={rec['gate_decision']}"
                )
            else:
                reason = f" ({rec['reason']})" if rec.get("reason") else ""
                ctx.console.print(
                    f"[yellow]Capture rejected for '{rec['skill_name']}'[/yellow] "
                    f"score={float(rec['eval_score']):.2f} decision={rec['gate_decision']}{reason}"
                )
            return

        if " " in rest:
            ctx.console.print("[yellow]Usage: /skill evolve [<name> | new [name] <pattern>][/yellow]")
            return
        try:
            rec = ctx.gateway.evolve_skills(mode="skill", skill_name=rest)
        except Exception as exc:
            ctx.console.print(f"[red]Evolve failed: {exc}[/red]")
            return
        if rec.get("accepted"):
            ctx.console.print(
                f"[green]Evolved '{rest}'[/green] type={rec['evolution_type']} "
                f"score={float(rec['eval_score']):.2f} decision={rec['gate_decision']}"
            )
        else:
            reason = f" ({rec['reason']})" if rec.get("reason") else ""
            ctx.console.print(
                f"[yellow]Evolution rejected for '{rest}'[/yellow] "
                f"type={rec['evolution_type']} score={float(rec['eval_score']):.2f} "
                f"decision={rec['gate_decision']}{reason}"
            )
        return

    if sub == "info":
        if not rest:
            try:
                data = ctx.gateway.list_skills_info()
            except Exception as exc:
                ctx.console.print(f"[red]Failed to fetch skill info: {exc}[/red]")
                return
            if data is None:
                ctx.console.print("[red]Gateway unreachable — failed to fetch skill info[/red]")
                return
            if not data.get("enabled", True):
                ctx.console.print("[dim]Skill module not enabled[/dim]")
                return
            items = list(data.get("items") or [])
            if not items:
                ctx.console.print("[dim]No skills registered[/dim]")
                return
            for item in items:
                ctx.console.print(
                    f"  [cyan]{item['skill_name']}[/cyan] eff={float(item['effective_rate']):.0%} "
                    f"trend={item['trend']}"
                )
            return

        try:
            report = ctx.gateway.get_skill_info(rest)
        except Exception as exc:
            ctx.console.print(f"[red]Skill info failed: {exc}[/red]")
            return
        ctx.console.print(
            f"[bold]{report['skill_name']}[/bold] sel={report['window_selections']} "
            f"eff={float(report['effective_rate']):.0%} app={float(report['applied_rate']):.0%} "
            f"comp={float(report['completion_rate']):.0%} fb={float(report['fallback_rate']):.0%} "
            f"trend={report['trend']}"
        )
        if report.get("advice"):
            ctx.console.print(f"  [dim]{report['advice']}[/dim]")
        if report.get("recent_evolutions"):
            ctx.console.print("[bold]Recent evolutions:[/bold]")
            for row in report["recent_evolutions"]:
                ctx.console.print(
                    f"  [{row['gate_decision']}] type={row['evolution_type']} "
                    f"trigger={row['trigger']} score={float(row['eval_score']):.2f} "
                    f"ts={row['timestamp']}"
                )
        if report.get("recent_evals"):
            ctx.console.print("[bold]Recent evals:[/bold]")
            for j in report["recent_evals"]:
                applied = "[green]applied[/green]" if j.get("skill_applied") else "[red]not applied[/red]"
                note = f"\n    {j['deviation_note']}" if j.get("deviation_note") else ""
                ctx.console.print(
                    f"  {applied} task={j.get('task_id')} ts={j.get('timestamp')}{note}"
                )
        return

    # ---- 裸名激活（校验链：无法验证或未启用时绝不静默激活） ----
    from engram.backend.app.cli.command_completer import (
        _SKILL_SUBS_NOARG,
        _SKILL_SUBS_WITHARG,
    )

    if " " in arg or arg in _SKILL_SUBS_NOARG or arg in _SKILL_SUBS_WITHARG:
        ctx.console.print(_skill_usage_text(ctx.state))
        return

    try:
        data = ctx.gateway.list_skills()
    except Exception as exc:
        ctx.console.print(f"[red]Failed to verify skill '{arg}': {exc}[/red]")
        return
    if data is None:
        ctx.console.print(f"[red]Gateway unreachable — cannot verify skill '{arg}'[/red]")
        return
    if not data.get("enabled", True):
        ctx.console.print("[dim]Skill module not enabled[/dim]")
        return
    active_names = {str(s.get("name", "")) for s in (data.get("skills") or [])}
    if arg not in active_names:
        cur = ctx.state.get("skill_override") or []
        cur_label = ",".join(cur) if cur else "(none)"
        ctx.console.print(
            f"[red]Skill not found: {arg}[/red] — 见 /skill list"
            f"  (current override: {cur_label})"
        )
        return
    ctx.state["skill_override"] = [arg]
    ctx.console.print(f"[green]Skill '{arg}' activated[/green]")


def _cmd_mcp(ctx: CommandContext) -> None:
    """MCP 命令：list | reload（经由 Gateway /mcp/* 端点）。"""
    arg = ctx.arg.strip()
    if arg == "list":
        if ctx.gateway is None:
            ctx.console.print("[red]Gateway not connected — MCP list unavailable[/red]")
            return
        try:
            data = ctx.gateway.list_mcp_servers()
        except Exception as exc:
            ctx.console.print(f"[red]Failed to list MCP servers: {exc}[/red]")
            return
        if data is None:
            ctx.console.print("[red]Gateway unreachable — failed to list MCP servers[/red]")
            return
        if not data.get("enabled", True):
            ctx.console.print("[dim]MCP module not enabled[/dim]")
            return
        servers = list(data.get("servers") or [])
        if not servers:
            ctx.console.print("[dim]No MCP servers configured[/dim]")
            return
        ctx.console.print("[bold]MCP servers:[/bold]")
        for s in servers:
            health_color = "green" if s.get("health_state") == "healthy" else "red"
            ctx.console.print(
                f"  [cyan]{s['name']}[/cyan] {s['transport']} "
                f"tools={s['tool_count']} "
                f"[{health_color}]{s['health_state']}[/{health_color}]"
            )
        return
    if arg == "reload":
        ctx.state["pending_mcp_reload"] = True
        ctx.console.print("[green]MCP tools will reload via gateway[/green]")
        return
    ctx.console.print("[yellow]Usage: /mcp list | /mcp reload[/yellow]")


def _cmd_rounds(ctx: CommandContext) -> None:
    """循环预算（搜索/工具轮数上界）：<n> | off。runtime-knobs。"""
    arg = ctx.arg.strip()
    default = int(ctx.state.get("default_max_loop_steps") or 20)
    if not arg:
        cur = ctx.state.get("max_loop_steps")
        ctx.console.print(
            f"[yellow]Usage: /rounds <n> | /rounds off  "
            f"(current: {cur if cur else f'default {default}'})[/yellow]"
        )
        return
    if arg == "off":
        ctx.state["max_loop_steps"] = None
        ctx.console.print(f"[green]Loop budget restored to config default ({default})[/green]")
        return
    try:
        n = int(arg)
    except ValueError:
        n = 0
    if n < 1:
        ctx.console.print("[yellow]Usage: /rounds <n>（n 为 ≥1 的整数）[/yellow]")
        return
    ctx.state["max_loop_steps"] = n
    ctx.console.print(f"[green]Loop budget set: {n} rounds (applies next round)[/green]")


def _cmd_effort(ctx: CommandContext) -> None:
    """思考强度（归一化档位）：off|low|medium|high。runtime-knobs。"""
    levels = ("off", "low", "medium", "high")
    arg = ctx.arg.strip().lower()
    cur = ctx.state.get("reasoning_effort")
    if not arg:
        ctx.console.print(
            f"[yellow]Usage: /effort off|low|medium|high  "
            f"(current: {cur if cur else 'provider default'})[/yellow]"
        )
        return
    if arg not in levels:
        ctx.console.print("[yellow]Usage: /effort off|low|medium|high[/yellow]")
        return
    if arg == "off":
        ctx.state["reasoning_effort"] = None
        ctx.console.print("[green]Reasoning effort restored to provider default[/green]")
        return
    ctx.state["reasoning_effort"] = arg
    ctx.console.print(
        f"[green]Reasoning effort set: {arg} (applies next round; "
        f"unsupported providers ignore it)[/green]"
    )


def _cmd_window(ctx: CommandContext) -> None:
    """上下文窗口覆写（token；仅影响压缩触发时机）：<n> | off。runtime-knobs。"""
    arg = ctx.arg.strip()
    if not arg:
        cur = ctx.state.get("context_window")
        ctx.console.print(
            f"[yellow]Usage: /window <n> | /window off  "
            f"(current: {cur if cur else 'auto (model table)'})[/yellow]"
        )
        return
    if arg == "off":
        ctx.state["context_window"] = None
        ctx.console.print("[green]Context window restored to auto resolution[/green]")
        return
    try:
        n = int(arg)
    except ValueError:
        n = 0
    if n < 1000:
        ctx.console.print("[yellow]Usage: /window <n>（n 为 ≥1000 的 token 数）[/yellow]")
        return
    ctx.state["context_window"] = n
    ctx.console.print(
        f"[green]Context window set: {n} tok (只影响压缩时机，不改变模型真实上限)[/green]"
    )


# ---- 模块级 registry：注册全部 builtin 命令 ----

_registry = CommandRegistry()
_registry.register(CommandSpec("/help", "Show this help", _cmd_help))
_registry.register(CommandSpec("/expert", "Switch to expert mode (deep research), applies next round", _cmd_expert))
_registry.register(CommandSpec("/default", "Switch to default mode (lightweight chat), applies next round", _cmd_default))
_registry.register(CommandSpec("/report", "Generate report from current session; optional topic", _cmd_report))
_registry.register(CommandSpec("/guide", "Guided setup: enable local .env features step by step", _cmd_guide))
_registry.register(CommandSpec("/expand", "Expand last round tool results and Thought", _cmd_expand))
_registry.register(CommandSpec("/thinking", "Toggle Thought fold row display (on|off)", _cmd_thinking))
_registry.register(CommandSpec("/tools", "List available tools", _cmd_tools))
_registry.register(CommandSpec("/model", "Show or switch model (<provider> [model]); applies next round", _cmd_model))
_registry.register(CommandSpec("/thread", "Show session and thread info", _cmd_thread))
_registry.register(CommandSpec("/prompt", "Prompt management (list|show <cat/name>|reload)", _cmd_prompt))
_registry.register(CommandSpec("/rounds", "Loop/search budget: <n>|off; applies next round", _cmd_rounds))
_registry.register(CommandSpec("/effort", "Reasoning effort: off|low|medium|high; applies next round", _cmd_effort))
_registry.register(CommandSpec("/window", "Context window override (tokens): <n>|off; affects compaction timing", _cmd_window))
_registry.register(CommandSpec("/skill", "Skill control (list [query]|<name>|off|evolve [<name>|new]|info [name])", _cmd_skill))
_registry.register(CommandSpec("/mcp", "MCP control (list|reload)", _cmd_mcp))


def get_registry() -> CommandRegistry:
    """供 ``main.py`` / ``tui/app.py`` 构造 ``SlashCommandCompleter`` 时获取注册表实例。"""
    return _registry


def handle_command(
    cmd: str,
    console: Console,
    renderer: Any,
    state: dict[str, Any],
    gateway: Any = None,
    *,
    session_id: str | None = None,
    thread_id: str | None = None,
    is_remote_gateway: bool = False,
) -> bool:
    """处理 / 命令。返回 True=退出，False=继续。"""
    parts = cmd.strip().split(maxsplit=1)
    name = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    spec = _registry.get(name)
    if spec is None:
        console.print(f"[yellow]Unknown command: {cmd}[/yellow]")
        return False

    ctx = CommandContext(
        console=console,
        renderer=renderer,
        state=state,
        gateway=gateway,
        arg=arg,
        session_id=session_id,
        thread_id=thread_id,
        is_remote_gateway=is_remote_gateway,
    )
    result = spec.handler(ctx)
    return result if isinstance(result, bool) else False
