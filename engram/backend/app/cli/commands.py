"""commands — CLI 命令系统（/help /guide /expert /default /report /expand /thinking /tools /model /thread /prompt）。

退出统一走 Ctrl+C（/exit 已移除）；清屏统一走 Ctrl+L（/clear 已移除）。
命令发现唯一入口为 /help（Ctrl+P 占位面板已删除）。

命令以 / 开头，``handle_command`` 从 ``CommandRegistry`` 查 handler 分发。
返回 True 表示退出 CLI，False 继续循环。

``_cmd_help`` 文案与 ``/`` 补全菜单的 ``display_meta`` 共用同一份 ``CommandSpec.description``，
避免两处维护。``CommandRegistry.register_skill()`` 预留接口见 ``registry.py``。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from rich.console import Console

from engram.backend.app.cli.registry import CommandRegistry, CommandSpec
from engram.backend.app.cli.stream_handler import StreamRenderer


@dataclass
class CommandContext:
    """单次命令调用的上下文——统一 ``_cmd_*`` 函数签名，让 ``handle_command`` 能通过 registry 泛化分发。"""

    console: Console
    renderer: StreamRenderer
    state: dict[str, Any]
    runtime: Any
    arg: str


# ---- handler 函数（签名统一为 ctx → bool | None） ----


def _cmd_help(ctx: CommandContext) -> None:
    ctx.console.print("[bold]Available commands:[/bold]")
    for spec in _registry.list_all():
        ctx.console.print(f"  [cyan]{spec.name}[/cyan]     {spec.description}")
    # TUI 快捷键（与 EngramTUI.BINDINGS 实际一致——tui-research-cockpit 任务 6.5；
    # 修改 app.py 的 BINDINGS 时必须同步更新这里）
    ctx.console.print("[bold]Keyboard shortcuts (TUI):[/bold]")
    ctx.console.print(
        "  [cyan]Ctrl+K[/cyan]     会话切换 / 新建会话\n"
        "  [cyan]Ctrl+O[/cyan]     Run 时间线（运行历史 + 事件）\n"
        "  [cyan]Ctrl+G[/cyan]     Memory 面板（统计 + 记忆列表）\n"
        "  [cyan]Ctrl+U[/cyan]     Inspector（模型/模式/能力 + Context 预算）\n"
        "  [cyan]Ctrl+N[/cyan]     MCP 面板\n"
        "  [cyan]Ctrl+B[/cyan]     设置面板（API Key 等）\n"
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
    """标记 pending_report，主循环检测后调 _trigger_report（避免 commands.py 依赖 main.py）。

    空字符串 "" 表"pending 无 topic"，None 表"未设 pending"——区分避免 sentinel 冲突。
    """
    ctx.state["pending_report"] = ctx.arg.strip()


def _cmd_exit(ctx: CommandContext) -> bool:
    return True


def _cmd_guide(ctx: CommandContext) -> None:
    """/guide：分步配置向导。

    TUI：打开 GuideScreen 弹层（pending_guide 标记，由 _handle_command 消费——
    commands.py 不依赖 TUI 模块，保持导入方向单向）。legacy CLI：提示走
    engram init（TUI 专属交互在滚动 CLI 无弹层承载）。
    """
    ctx.state["pending_guide"] = True
    ctx.console.print(
        "[green]/guide 向导将在对话区上方打开（TUI）。[/green]"
        "[dim]（传统滚动 CLI 请运行 engram init 完成配置引导）[/dim]"
    )


def _cmd_expand(ctx: CommandContext) -> None:
    ctx.renderer.expand_last_round()


def _cmd_thinking(ctx: CommandContext) -> None:
    # 语义：toggle Thought 折叠行（非逐 token 流）——与 stream_handler._render_thinking 联动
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
    try:
        from engram.backend.agents.agent_tools.available import get_available_tools
        from engram.backend.agents.agent_tools.mcp_metadata import is_mcp_tool

        reg = getattr(ctx.runtime, "capability_registry", None) if ctx.runtime is not None else None
        reg_tools = getattr(reg, "tools", None) if reg is not None else None
        seen: set[str] = set()
        tools_list: list[tuple[str, Any]] = []

        if isinstance(reg_tools, dict) and reg_tools:
            for name, tool in reg_tools.items():
                if name == "web_search_mcp":
                    continue
                tname = getattr(tool, "name", name)
                if tname not in seen:
                    seen.add(tname)
                    tools_list.append((tname, tool))
        else:
            for t in get_available_tools(include_mcp=True):
                if t.name not in seen:
                    seen.add(t.name)
                    tools_list.append((t.name, t))

        mcp_mgr = getattr(ctx.runtime, "mcp_manager", None) if ctx.runtime is not None else None
        if mcp_mgr is not None and hasattr(mcp_mgr, "get_tools"):
            try:
                mcp_tools = mcp_mgr.get_tools(["core", "deferred"])
                if isinstance(mcp_tools, (list, tuple, set)):
                    for t in mcp_tools:
                        if t.name not in seen:
                            seen.add(t.name)
                            tools_list.append((t.name, t))
            except Exception:
                pass

        ctx.console.print("[bold]Available tools:[/bold]")
        for tname, tool in tools_list:
            tag = " [green](mcp)[/green]" if is_mcp_tool(tool) else ""
            ctx.console.print(f"  [cyan]{tname}[/cyan]{tag}")
    except Exception as exc:
        ctx.console.print(f"[red]Failed to list tools: {exc}[/red]")


def _cmd_model(ctx: CommandContext) -> None:
    arg = ctx.arg.strip()
    # 无参：显示当前路由链
    if not arg:
        try:
            from engram.backend.agents.leader.agent import _resolve_actual_model_name
            name = _resolve_actual_model_name(ctx.runtime.capability_registry)
            ctx.console.print(f"[bold]Model routing:[/bold] [cyan]{name}[/cyan]")
        except Exception as exc:
            ctx.console.print(f"[red]Failed to get model info: {exc}[/red]")
        return

    # 有参：<provider> [model] —— 设 pending_model_switch，主循环检测后调 runtime.switch_model
    parts = arg.split(maxsplit=1)
    provider = parts[0]
    model = parts[1].strip() if len(parts) > 1 else None
    try:
        from engram.backend.agents.config.provider_config import get_provider_config
        cfg = get_provider_config(provider)
    except Exception as exc:
        ctx.console.print(f"[red]Unknown provider '{provider}': {exc}[/red]")
        return
    if cfg.provider not in ("fake",) and not cfg.api_key:
        ctx.console.print(f"[red]Provider '{provider}' has no API key in .env (set {provider.upper()}_API_KEY)[/red]")
        return
    model_label = model or cfg.model
    ctx.state["pending_model_switch"] = (provider, model)
    ctx.console.print(f"[green]Model will switch to {provider}/{model_label} next round[/green]")


def _cmd_thread(ctx: CommandContext) -> None:
    ctx.console.print(f"[bold]Thread ID:[/bold] [cyan]{ctx.runtime.thread_id}[/cyan]")
    ctx.console.print(f"[bold]Thread dir:[/bold] [dim]{ctx.runtime.thread_dir}[/dim]")
    try:
        import json
        events_path = ctx.runtime.thread_journal.events_path
        if events_path.exists():
            lines = events_path.read_text(encoding="utf-8").strip().split("\n\n")
            runs = []
            for block in lines[-10:]:
                if block.strip():
                    try:
                        evt = json.loads(block.split("\n")[0] if "\n" in block else block)
                        if evt.get("event_type") == "run.started":
                            runs.append(evt.get("run_id", "?"))
                    except Exception:
                        pass
            if runs:
                ctx.console.print("[bold]Recent runs:[/bold]")
                for rid in runs[-5:]:
                    ctx.console.print(f"  [dim]{rid}[/dim]")
    except Exception:
        pass


def _cmd_prompt(ctx: CommandContext) -> None:
    """Prompt 管理命令：/prompt list | /prompt show <cat/name> | /prompt reload"""
    from engram.backend.agents.prompts import get_prompt_manager

    pm = get_prompt_manager()
    arg = ctx.arg
    if not arg or arg == "list":
        prompts = pm.list_prompts()
        if not prompts:
            ctx.console.print("[dim]No prompts found[/dim]")
            return
        ctx.console.print("[bold]Available prompts:[/bold]")
        for p in prompts:
            text, source = pm.load_raw(p.split("/")[0], p.split("/")[1])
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
    import re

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

    if sub == "list":
        mgr = getattr(ctx.runtime, "skill_manager", None)
        if mgr is None:
            ctx.console.print("[dim]Skill module not enabled[/dim]")
            return
        skills = mgr.list_skills()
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

        # 带 query 过滤：先匹配已注册 skill，再补全 builtin_skills/ 目录结果
        q_lower = rest.lower()
        seen: set[str] = set()
        matches: list[dict[str, Any]] = []
        for s in skills:
            if q_lower in s["name"].lower() or q_lower in (s.get("description") or "").lower():
                seen.add(s["name"])
                matches.append({
                    "name": s["name"],
                    "description": s.get("description", ""),
                    "source": "active",
                })
        if hasattr(mgr, "search_builtin_skills"):
            try:
                for b in mgr.search_builtin_skills(rest):
                    if b["name"] not in seen:
                        seen.add(b["name"])
                        matches.append({
                            "name": b["name"],
                            "description": b.get("description", ""),
                            "source": f"builtin/{b.get('category', '-')}",
                            "status": "active" if b.get("is_active") else "on-demand",
                        })
            except Exception:
                pass
        if not matches:
            ctx.console.print(f"[dim]No skills matching '{rest}'[/dim]")
            return
        ctx.console.print(f"[bold]Skills matching '{rest}':[/bold]")
        for m in matches:
            desc = " ".join((m.get("description") or "").split())
            if desc:
                ctx.console.print(f"  [cyan]{m['name']}[/cyan] [dim]— {desc}[/dim]")
            else:
                ctx.console.print(f"  [cyan]{m['name']}[/cyan]")
        return

    if arg == "off":
        ctx.state["skill_override"] = []
        ctx.console.print("[green]Skill override cleared (agent may auto-select)[/green]")
        return

    if sub == "evolve":
        mgr = getattr(ctx.runtime, "skill_manager", None)
        if mgr is None:
            ctx.console.print("[dim]Skill module not enabled (ENGRAM_SKILL_ENABLED=true)[/dim]")
            return
        evo = mgr.get_evolution_manager()
        if evo is None and hasattr(mgr, "ensure_evolution_manager"):
            reg = getattr(ctx.runtime, "capability_registry", None)
            llm = None
            if reg is not None and hasattr(reg, "get_model"):
                try:
                    llm = reg.get_model("researcher")
                except Exception:
                    llm = None
            if llm is None:
                ctx.console.print("[red]Skill evolution unavailable: researcher model not configured[/red]")
                return
            journal = getattr(ctx.runtime, "thread_journal", None)
            try:
                evo = mgr.ensure_evolution_manager(llm=llm, journal=journal)
            except Exception as exc:
                ctx.console.print(f"[red]Failed to initialize skill evolution: {exc}[/red]")
                return
        if evo is None:
            ctx.console.print("[dim]Skill evolution not enabled (ENGRAM_SKILL_EVOLVE_ENABLED=true)[/dim]")
            return
        if not rest:
            try:
                records = evo.run_cycle()
                if not records:
                    ctx.console.print("[dim]Evolution cycle finished: no skills triggered[/dim]")
                else:
                    ctx.console.print(f"[green]Evolution cycle finished: {len(records)} processed[/green]")
                    for rec in records:
                        ctx.console.print(
                            f"  [cyan]{rec.skill_name}[/cyan] type={rec.evolution_type} "
                            f"score={rec.eval_score:.2f} decision={rec.gate_decision}"
                        )
            except Exception as exc:
                ctx.console.print(f"[red]Evolution cycle failed: {exc}[/red]")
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
                rec = evo.capture_skill(pattern, cap_name)
                accepted = (
                    rec.gate_decision in ("accept", "accept_new_best")
                    and rec.created_version_id is not None
                )
                if accepted:
                    ctx.console.print(
                        f"[green]Captured '{rec.skill_name}'[/green] score={rec.eval_score:.2f} "
                        f"decision={rec.gate_decision}"
                    )
                else:
                    ctx.console.print(
                        f"[yellow]Capture rejected for '{rec.skill_name}'[/yellow] "
                        f"score={rec.eval_score:.2f} decision={rec.gate_decision}"
                    )
            except Exception as exc:
                ctx.console.print(f"[red]Capture failed: {exc}[/red]")
            return

        if " " in rest:
            ctx.console.print("[yellow]Usage: /skill evolve [<name> | new [name] <pattern>][/yellow]")
            return
        try:
            rec = evo.evolve_skill(rest)
            accepted = (
                rec.gate_decision in ("accept", "accept_new_best")
                and rec.created_version_id is not None
            )
            if accepted:
                ctx.console.print(
                    f"[green]Evolved '{rest}'[/green] type={rec.evolution_type} "
                    f"score={rec.eval_score:.2f} decision={rec.gate_decision}"
                )
            else:
                ctx.console.print(
                    f"[yellow]Evolution rejected for '{rest}'[/yellow] "
                    f"type={rec.evolution_type} score={rec.eval_score:.2f} "
                    f"decision={rec.gate_decision}"
                )
        except ValueError as exc:
            ctx.console.print(f"[red]{exc}[/red]")
        except Exception as exc:
            ctx.console.print(f"[red]Evolve failed: {exc}[/red]")
        return

    if sub == "info":
        mgr = getattr(ctx.runtime, "skill_manager", None)
        if mgr is None:
            ctx.console.print("[dim]Skill module not enabled[/dim]")
            return
        from engram.backend.agents.skill.eval.runtime_tracker import RuntimeTracker

        tracker = RuntimeTracker(mgr.store)
        if not rest:
            active = mgr.store.list_active()
            if not active:
                ctx.console.print("[dim]No skills registered[/dim]")
                return
            for rec in active:
                report = tracker.health_report(rec.skill_id)
                ctx.console.print(
                    f"  [cyan]{report.skill_name}[/cyan] eff={report.effective_rate:.0%} "
                    f"trend={report.trend}"
                )
            return

        rec = mgr.store.get_active(rest)
        if rec is None:
            ctx.console.print(f"[red]Skill not found: {rest}[/red]")
            return
        report = tracker.health_report(rec.skill_id)
        ctx.console.print(
            f"[bold]{report.skill_name}[/bold] sel={report.window_selections} "
            f"eff={report.effective_rate:.0%} app={report.applied_rate:.0%} "
            f"comp={report.completion_rate:.0%} fb={report.fallback_rate:.0%} "
            f"trend={report.trend}"
        )
        if report.advice:
            ctx.console.print(f"  [dim]{report.advice}[/dim]")

        history = mgr.store.get_evolution_history(rest, limit=5) if hasattr(mgr.store, "get_evolution_history") else []
        if history:
            ctx.console.print("[bold]Recent evolutions:[/bold]")
            for row in history:
                ctx.console.print(
                    f"  [{row['gate_decision']}] type={row['evolution_type']} "
                    f"trigger={row['trigger']} score={row['eval_score']:.2f} "
                    f"ts={row['timestamp']}"
                )
        judgments = mgr.store.get_judgments(rec.skill_id, limit=5) if hasattr(mgr.store, "get_judgments") else []
        if judgments:
            ctx.console.print("[bold]Recent evals:[/bold]")
            for j in judgments:
                applied = "[green]applied[/green]" if j.skill_applied else "[red]not applied[/red]"
                ctx.console.print(
                    f"  {applied} task={j.task_id} ts={j.timestamp}"
                    + (f"\n    {j.deviation_note}" if j.deviation_note else "")
                )
        return

    # ---- 裸名激活（校验链） ----
    from engram.backend.app.cli.command_completer import (
        _SKILL_SUBS_NOARG,
        _SKILL_SUBS_WITHARG,
    )

    if " " in arg or arg in _SKILL_SUBS_NOARG or arg in _SKILL_SUBS_WITHARG:
        ctx.console.print(_skill_usage_text(ctx.state))
        return
    mgr = getattr(ctx.runtime, "skill_manager", None)
    if mgr is not None:
        rec = mgr.store.get_active(arg)
        if rec is None:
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
    """MCP 命令：list | reload。

    - list：展示 servers + transport + 工具数 + 健康状态
    - reload：设 pending_mcp_reload，主循环检测后 runtime.reload_mcp_tools() 重建 graph
    """
    arg = ctx.arg.strip()
    mgr = getattr(ctx.runtime, "mcp_manager", None)
    if arg == "list":
        if mgr is None:
            ctx.console.print("[dim]MCP module not enabled[/dim]")
            return
        servers = mgr.list_servers()
        if not servers:
            ctx.console.print("[dim]No MCP servers configured[/dim]")
            return
        ctx.console.print("[bold]MCP servers:[/bold]")
        for s in servers:
            health_color = "green" if s["health_state"] == "healthy" else "red"
            ctx.console.print(
                f"  [cyan]{s['name']}[/cyan] {s['transport']} "
                f"tools={s['tool_count']} "
                f"[{health_color}]{s['health_state']}[/{health_color}]"
            )
        return
    if arg == "reload":
        ctx.state["pending_mcp_reload"] = True
        ctx.console.print("[green]MCP tools will reload next round[/green]")
        return
    ctx.console.print("[yellow]Usage: /mcp list | /mcp reload[/yellow]")


def _cmd_rounds(ctx: CommandContext) -> None:
    """循环预算（搜索/工具轮数上界）：<n> | off。runtime-knobs。"""
    arg = ctx.arg.strip()
    default = ctx.runtime.config.runtime.max_loop_steps if ctx.runtime is not None else 4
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
_registry.register(CommandSpec("/report", "Generate report from current thread; optional topic", _cmd_report))
_registry.register(CommandSpec("/guide", "Guided setup: enable features step by step", _cmd_guide))
_registry.register(CommandSpec("/expand", "Expand last round tool results and Thought", _cmd_expand))
_registry.register(CommandSpec("/thinking", "Toggle Thought fold row display (on|off)", _cmd_thinking))
_registry.register(CommandSpec("/tools", "List available tools", _cmd_tools))
_registry.register(CommandSpec("/model", "Show or switch model (<provider> [model]); applies next round", _cmd_model))
_registry.register(CommandSpec("/thread", "Show thread info", _cmd_thread))
_registry.register(CommandSpec("/prompt", "Prompt management (list|show <cat/name>|reload)", _cmd_prompt))
_registry.register(CommandSpec("/rounds", "Loop/search budget: <n>|off; applies next round", _cmd_rounds))
_registry.register(CommandSpec("/effort", "Reasoning effort: off|low|medium|high; applies next round", _cmd_effort))
_registry.register(CommandSpec("/window", "Context window override (tokens): <n>|off; affects compaction timing", _cmd_window))
_registry.register(CommandSpec("/skill", "Skill control (list [query]|<name>|off|evolve [<name>|new]|info [name])", _cmd_skill))
_registry.register(CommandSpec("/mcp", "MCP control (list|reload)", _cmd_mcp))


def get_registry() -> CommandRegistry:
    """供 ``main.py`` 构造 ``SlashCommandCompleter`` 时获取注册表实例。"""
    return _registry


def handle_command(
    cmd: str,
    console: Console,
    renderer: StreamRenderer,
    state: dict[str, Any],
    runtime: Any,
) -> bool:
    """处理 / 命令。返回 True=退出 CLI，False=继续。

    从 ``CommandRegistry.get(name)`` 查 handler，构造 ``CommandContext`` 后调用。
    未命中时打印 ``Unknown command`` 并返回 False。
    """
    parts = cmd.strip().split(maxsplit=1)
    name = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    spec = _registry.get(name)
    if spec is None:
        console.print(f"[yellow]Unknown command: {cmd}[/yellow]")
        return False

    ctx = CommandContext(console=console, renderer=renderer, state=state, runtime=runtime, arg=arg)
    result = spec.handler(ctx)
    return result if isinstance(result, bool) else False
