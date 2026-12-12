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
from datetime import datetime
from pathlib import Path
from typing import Any

from rich.console import Console, Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from engram.backend.app.cli.registry import CommandRegistry, CommandSpec
from engram.backend.app.i18n import (
    get_locale,
    localize_skill_advice,
    localize_skill_description,
    set_locale,
    t,
)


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


def _gateway_error_msg(gateway: Any, fallback: str) -> str:
    if gateway is not None and hasattr(gateway, "error_hint"):
        try:
            return str(gateway.error_hint(fallback))
        except Exception:
            pass
    return fallback


def _gw_status(ctx: CommandContext) -> dict[str, Any] | None:
    if ctx.gateway is None or not hasattr(ctx.gateway, "status"):
        return None
    try:
        return ctx.gateway.status()
    except Exception:
        return None


# ---- handler 函数（签名统一为 ctx → bool | None） ----


def command_description(spec: CommandSpec) -> str:
    """Return the localized description for a command spec."""
    key = f"cmd.{spec.name}.desc"
    translated = t(key)
    return spec.description if translated == key else translated


def _sync_registry_descriptions() -> None:
    for spec in _registry.list_all():
        if spec.source == "builtin":
            spec.description = command_description(spec)


MAX_SUBAGENT_COUNT = 5


def _cmd_help(ctx: CommandContext) -> None:
    ctx.console.print(f"[bold #F2F2EE]{t('help.commands_title')}[/bold #F2F2EE]")
    expert_mode = ctx.state.get("mode") == "expert"
    for spec in _registry.list_all(expert_mode=expert_mode):
        desc = command_description(spec)
        ctx.console.print(f"  [#F97316]{spec.name}[/#F97316]     {desc}")
    ctx.console.print(f"[bold #F2F2EE]{t('help.shortcuts_title')}[/bold #F2F2EE]")
    ctx.console.print(
        f"  [#F97316]Ctrl+E[/#F97316]     {t('help.shortcut.expand')}\n"
        f"  [#F97316]Ctrl+K[/#F97316]     {t('help.shortcut.sessions')}\n"
        f"  [#F97316]Ctrl+O[/#F97316]     {t('help.shortcut.runs')}\n"
        f"  [#F97316]Ctrl+G[/#F97316]     {t('help.shortcut.memory')}\n"
        f"  [#F97316]Ctrl+U[/#F97316]     {t('help.shortcut.inspector')}\n"
        f"  [#F97316]Ctrl+N[/#F97316]     {t('help.shortcut.mcp')}\n"
        f"  [#F97316]Ctrl+B[/#F97316]     {t('help.shortcut.settings')}\n"
        f"  [#F97316]Ctrl+L[/#F97316]     {t('help.shortcut.clear')}\n"
        f"  [#F97316]Esc[/#F97316]        {t('help.shortcut.esc')}\n"
        f"  [#F97316]Ctrl+C[/#F97316]     {t('help.shortcut.exit')}"
    )


def _cmd_expert(ctx: CommandContext) -> None:
    ctx.state["pending_expert_mode"] = True
    ctx.console.print("[green]Mode will switch to expert next round[/green]")


def _cmd_default(ctx: CommandContext) -> None:
    ctx.state["pending_expert_mode"] = False
    ctx.state["subagent_policy"] = "auto"
    ctx.console.print("[green]Mode will switch to default next round[/green]")


_INT_TOKEN_RE = re.compile(r"^[+-]?\d+$")


def parse_subagent_arg(raw: str) -> dict[str, Any]:
    """Parse `/subagent` argument into status / policy / dispatch instruction."""
    arg = str(raw or "").strip()
    if not arg:
        return {"action": "status"}

    parts = arg.split(maxsplit=1)
    first = parts[0]
    rest = parts[1].strip() if len(parts) > 1 else ""

    if len(parts) == 1 and first.lower() == "auto":
        return {"action": "set_policy", "policy": "auto", "valid": True}

    if _INT_TOKEN_RE.match(first):
        count = int(first)
        valid = 1 <= count <= MAX_SUBAGENT_COUNT
        if not rest:
            return {"action": "set_policy", "policy": count, "valid": valid}
        return {
            "action": "dispatch",
            "mode": "count",
            "count": count,
            "query": rest,
            "valid": valid,
        }

    return {
        "action": "dispatch",
        "mode": "auto",
        "count": None,
        "query": arg,
        "valid": True,
    }


def _cmd_subagent(ctx: CommandContext) -> None:
    """Inspect/set subagent policy or dispatch a parallel run (auto-enables expert mode for run)."""
    parsed = parse_subagent_arg(ctx.arg)
    action = parsed["action"]

    if action == "status":
        policy = ctx.state.get("subagent_policy", "auto")
        ctx.console.print(
            f"[bold #F2F2EE]{t('subagent.policy_status', policy=policy, max=MAX_SUBAGENT_COUNT)}[/bold #F2F2EE]"
        )
        return

    if action == "set_policy":
        if parsed["policy"] == "auto":
            ctx.state["subagent_policy"] = "auto"
            ctx.console.print(f"[green]{t('subagent.policy_set_auto')}[/green]")
            return
        if not parsed.get("valid"):
            ctx.console.print(f"[yellow]{t('subagent.invalid_count', max=MAX_SUBAGENT_COUNT)}[/yellow]")
            return
        ctx.state["subagent_policy"] = parsed["policy"]
        ctx.console.print(
            f"[green]{t('subagent.policy_set_count', count=parsed['policy'])}[/green]"
        )
        return

    if not parsed.get("valid"):
        ctx.console.print(f"[yellow]{t('subagent.invalid_count', max=MAX_SUBAGENT_COUNT)}[/yellow]")
        return

    dispatch: dict[str, Any] = {
        "query": parsed["query"],
        "subagent_dispatch": {
            "mode": parsed["mode"],
            "count": parsed["count"],
            "explicit": True,
        },
    }
    ctx.state["pending_dispatch"] = dispatch


def parse_pi_arg(raw: str) -> dict[str, Any]:
    """Parse ``/pi`` argument into status or dispatch instruction."""
    arg = str(raw or "").strip()
    if not arg:
        return {"action": "status"}
    return {"action": "dispatch", "query": arg}


def _resolve_multiagent_status(ctx: CommandContext) -> tuple[list[str], dict[str, Any]]:
    ma = ctx.state.get("multiagent")
    if isinstance(ma, dict) and (ma.get("specialists") or ma.get("pi_status")):
        specialists = [str(s) for s in (ma.get("specialists") or []) if s]
        pi_status = dict(ma.get("pi_status") or {})
        return specialists, pi_status
    status = _gw_status(ctx)
    if isinstance(status, dict) and isinstance(status.get("multiagent"), dict):
        ctx.state["multiagent"] = status["multiagent"]
        ma = status["multiagent"]
        specialists = [str(s) for s in (ma.get("specialists") or []) if s]
        pi_status = dict(ma.get("pi_status") or {})
        return specialists, pi_status
    return [], {}


def _cmd_pi(ctx: CommandContext) -> None:
    """Inspect Gateway-authoritative Pi status or deterministically dispatch task to Pi."""
    parsed = parse_pi_arg(ctx.arg)
    action = parsed["action"]

    specialists, pi_status = _resolve_multiagent_status(ctx)
    gw_installed = bool(pi_status.get("installed", False)) if pi_status else ("pi" in specialists)
    gw_version = pi_status.get("version") or "installed"
    gw_exe = pi_status.get("executable") or "pi"
    gw_reason = str(pi_status.get("reason") or "")

    if action == "status":
        if "pi" in specialists:
            ctx.console.print(
                f"[green]{t('pi.status_ready_line', version=gw_version, path=gw_exe)}[/green]"
            )
        else:
            reason = gw_reason or (t("pi.reason_missing_cli") if not gw_installed else t("pi.reason_disabled"))
            ctx.console.print(
                f"[yellow]{t('pi.status_disabled_line', reason=reason)}[/yellow]"
            )
        return

    if "pi" not in specialists:
        hint = t("pi.unavailable_hint")
        if gw_reason:
            hint = f"{hint} ({gw_reason})"
        ctx.console.print(f"[yellow]{hint}[/yellow]")
        return

    dispatch: dict[str, Any] = {
        "query": parsed["query"],
        "specialist_override": "pi",
    }
    ctx.state["pending_dispatch"] = dispatch


def parse_report_arg(raw: str | dict[str, Any] | None) -> tuple[str, bool]:
    """解析 /report 参数或 pending_report 载荷为 (topic, full)。"""
    if isinstance(raw, dict):
        topic = str(raw.get("topic") or "").strip()
        return topic, bool(raw.get("full", False))
    tokens = str(raw or "").strip().split()
    full_flag = "--full" in tokens
    topic = " ".join(t for t in tokens if t != "--full").strip()
    return topic, full_flag


def build_report_summary_panel(
    result: dict[str, Any],
    *,
    topic: str = "",
    final_report: str = "",
) -> Panel:
    """构建 /report 紧凑摘要卡片（标题 / 要点 / 章节 / 统计 / 路径 / 展开提示）。"""
    from engram.backend.agents.reporting.markdown_reporter import extract_report_summary

    raw_src = result.get("source_count")
    src_arg = int(raw_src) if raw_src is not None else None
    extracted = extract_report_summary(
        final_report,
        topic=topic or None,
        source_count=src_arg,
    )
    title = str(result.get("title") or extracted["title"] or topic or t("report.default_title"))
    bullets = list(result.get("summary_bullets") or extracted["summary_bullets"] or [])[:4]
    sections = list(result.get("sections") or extracted["sections"] or [])[:6]
    char_count = int(
        result["char_count"] if result.get("char_count") is not None else extracted["char_count"]
    )
    source_count = int(
        result["source_count"]
        if result.get("source_count") is not None
        else extracted["source_count"]
    )
    artifact_path = result.get("artifact_path")

    parts: list[Any] = []
    if bullets:
        bullet_block = Text()
        for idx, b in enumerate(bullets):
            if idx:
                bullet_block.append("\n")
            bullet_block.append("■ ", style="#F97316")
            bullet_block.append(str(b), style="#F2F2EE")
        parts.append(bullet_block)
    if sections:
        sec_text = Text()
        sec_text.append(t("report.sections"), style="bold #F2F2EE")
        sec_text.append(" · ".join(str(s) for s in sections), style="#9CA3AF")
        parts.append(sec_text)
    stats_text = Text(t("report.stats", chars=char_count, sources=source_count), style="#F97316")
    parts.append(stats_text)
    if artifact_path:
        parts.append(Text(t("report.saved", path=artifact_path), style="#22C55E"))
    parts.append(Text(t("report.expand_hint"), style="#9CA3AF"))

    return Panel(
        Group(*parts),
        title=f"■ {title}",
        border_style="#F97316",
        padding=(0, 1),
    )


def _cmd_report(ctx: CommandContext) -> None:
    """标记 pending_report，由 TUI/CLI 调用 Gateway POST /sessions/{id}/report。"""
    topic, full_flag = parse_report_arg(ctx.arg)
    ctx.state["pending_report"] = {"topic": topic, "full": full_flag}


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


def _cmd_tools(ctx: CommandContext) -> None:
    status = _gw_status(ctx)
    tools: list[dict[str, Any]] = []
    if status is not None and isinstance(status.get("tools"), list):
        tools = list(status["tools"])
        ctx.state["tools"] = tools
    elif isinstance(ctx.state.get("tools"), list) and ctx.state["tools"]:
        tools = list(ctx.state["tools"])
    elif ctx.gateway is None:
        ctx.console.print("[red]Gateway not connected — cannot list tools[/red]")
        return
    elif status is None:
        msg = _gateway_error_msg(ctx.gateway, "Gateway unreachable — cannot list tools")
        ctx.console.print(f"[red]{msg}[/red]")
        return

    if not tools:
        ctx.console.print("[dim]No tools reported by gateway[/dim]")
        return
    ctx.console.print("[bold #F2F2EE]Available tools:[/bold #F2F2EE]")
    for tool in tools:
        name = str(tool.get("name", "?"))
        tag = " [#22C55E](mcp)[/#22C55E]" if tool.get("source") == "mcp" else ""
        ctx.console.print(f"  [#F97316]{name}[/#F97316]{tag}")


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
        ctx.console.print(f"[bold #F2F2EE]Model routing:[/bold #F2F2EE] [#F97316]{label}[/#F97316]")
        if status is None and ctx.gateway is not None and getattr(ctx.gateway, "last_error", None):
            ctx.console.print(
                f"[dim]{_gateway_error_msg(ctx.gateway, 'Gateway unreachable — showing cached model')}[/dim]"
            )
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
        ctx.console.print("[bold #F2F2EE]Available prompts:[/bold #F2F2EE]")
        for p in prompts:
            _text, source = pm.load_raw(p.split("/")[0], p.split("/")[1])
            tag = "[#22C55E](user)[/#22C55E]" if source == "user" else "[#9CA3AF](system)[/#9CA3AF]"
            ctx.console.print(f"  [#F97316]{p}[/#F97316] {tag}")
        return

    parts = arg.split(maxsplit=1)
    if parts[0] == "show" and len(parts) > 1:
        ref = parts[1].strip()
        if "/" not in ref:
            ctx.console.print("[#EAB308]Usage: /prompt show <category/name>[/#EAB308]")
            return
        cat, name = ref.split("/", 1)
        try:
            text, source = pm.load_raw(cat, name)
            tag = f"[#22C55E][{source}][/#22C55E]" if source == "user" else f"[#9CA3AF][{source}][/#9CA3AF]"
            ctx.console.print(f"{tag} [#F97316]{cat}/{name}[/#F97316]:")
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


_TREND_KEYS: dict[str, tuple[str, str]] = {
    "improving": ("skill.trend.improving", "#22C55E"),
    "up": ("skill.trend.improving", "#22C55E"),
    "stable": ("skill.trend.stable", "#9CA3AF"),
    "declining": ("skill.trend.declining", "#EF4444"),
    "down": ("skill.trend.declining", "#EF4444"),
    "degrading": ("skill.trend.declining", "#EF4444"),
    "insufficient_data": ("skill.trend.insufficient", "#9CA3AF"),
    "unknown": ("skill.trend.insufficient", "#9CA3AF"),
}


def _format_skill_trend(trend: str) -> Text:
    key, style = _TREND_KEYS.get(str(trend or "").lower(), ("skill.trend.insufficient", "dim"))
    return Text(t(key), style=style)


def _format_ts(ts: Any) -> str:
    raw = str(ts or "").strip()
    if not raw:
        return "-"
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return raw[:16]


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
            msg = _gateway_error_msg(ctx.gateway, "Gateway unreachable — failed to list skills")
            ctx.console.print(f"[red]{msg}[/red]")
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
            ctx.console.print("[bold #F2F2EE]Skills:[/bold #F2F2EE]")
            for s in skills:
                sname = str(s.get("name") or "")
                mark = " [#22C55E]● override[/#22C55E]" if sname in override else ""
                raw_desc = " ".join((s.get("description") or "").split())
                desc = " ".join(localize_skill_description(sname, raw_desc).split())
                if desc:
                    ctx.console.print(f"  [#F97316]{sname}[/#F97316]{mark} [#9CA3AF]— {desc}[/#9CA3AF]")
                else:
                    ctx.console.print(f"  [#F97316]{sname}[/#F97316]{mark}")
            return

        if not skills:
            ctx.console.print(f"[#9CA3AF]No skills matching '{rest}'[/#9CA3AF]")
            return
        ctx.console.print(f"[bold #F2F2EE]Skills matching '{rest}':[/bold #F2F2EE]")
        for m in skills:
            mname = str(m.get("name") or "")
            raw_desc = " ".join((m.get("description") or "").split())
            desc = " ".join(localize_skill_description(mname, raw_desc).split())
            if desc:
                ctx.console.print(f"  [#F97316]{mname}[/#F97316] [#9CA3AF]— {desc}[/#9CA3AF]")
            else:
                ctx.console.print(f"  [#F97316]{mname}[/#F97316]")
        return

    if sub == "evolve":
        if not rest:
            try:
                res = ctx.gateway.evolve_skills(mode="cycle")
            except Exception as exc:
                ctx.console.print(f"[#EF4444]Evolution cycle failed: {exc}[/#EF4444]")
                return
            records = list(res.get("records") or [])
            if not records:
                ctx.console.print("[#9CA3AF]Evolution cycle finished: no skills triggered[/#9CA3AF]")
            else:
                ctx.console.print(f"[#22C55E]Evolution cycle finished: {len(records)} processed[/#22C55E]")
                for rec in records:
                    ctx.console.print(
                        f"  [#F97316]{rec['skill_name']}[/#F97316] type={rec['evolution_type']} "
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
                msg = _gateway_error_msg(
                    ctx.gateway, "Gateway unreachable — failed to fetch skill info"
                )
                ctx.console.print(f"[red]{msg}[/red]")
                return
            if not data.get("enabled", True):
                ctx.console.print("[dim]Skill module not enabled[/dim]")
                return
            items = list(data.get("items") or [])
            if not items:
                ctx.console.print("[dim]No skills registered[/dim]")
                return
            table = Table(title=t("skill.info.overview_title"), border_style="#3A3F47", expand=True)
            table.add_column(t("skill.info.col.skill"), style="#F97316", no_wrap=True)
            table.add_column(t("skill.info.col.origin"), style="#9CA3AF", no_wrap=True)
            table.add_column(t("skill.info.col.selections"), justify="right", no_wrap=True)
            table.add_column(t("skill.info.col.effective"), justify="right", no_wrap=True)
            table.add_column(t("skill.info.col.applied"), justify="right", no_wrap=True)
            table.add_column(t("skill.info.col.trend"), no_wrap=True)
            table.add_column(t("skill.info.col.desc"), style="#F2F2EE", ratio=1)
            for item in items:
                sname = str(item.get("skill_name") or "")
                origin = str(item.get("origin") or "-")
                sel = str(item.get("window_selections", 0))
                eff = f"{float(item.get('effective_rate', 0.0)):.0%}"
                app = f"{float(item.get('applied_rate', 0.0)):.0%}"
                trend_text = _format_skill_trend(str(item.get("trend") or ""))
                raw_desc = " ".join(str(item.get("description") or "").split())
                desc = " ".join(localize_skill_description(sname, raw_desc).split())
                if len(desc) > 48:
                    desc = desc[:47] + "…"
                table.add_row(
                    sname,
                    origin,
                    sel,
                    eff,
                    app,
                    trend_text,
                    desc or "—",
                )
            ctx.console.print(table)
            return

        try:
            report = ctx.gateway.get_skill_info(rest)
        except Exception as exc:
            ctx.console.print(f"[#EF4444]Skill info failed: {exc}[/#EF4444]")
            return

        skill_name = str(report.get("skill_name") or rest)
        origin = str(report.get("origin") or "-")
        generation = str(report.get("generation", 0))
        enabled_label = t("skill.info.enabled") if report.get("enabled", True) else t("skill.info.disabled")
        allowed_tools = report.get("allowed_tools") or []
        tools_label = ", ".join(str(tr) for tr in allowed_tools) if allowed_tools else t("skill.info.unlimited")
        raw_desc = str(report.get("description") or "").strip()
        desc = localize_skill_description(skill_name, raw_desc).strip() or t("skill.info.none")

        meta_table = Table.grid(padding=(0, 2))
        meta_table.add_column(style="bold #F97316")
        meta_table.add_column(style="#F2F2EE")
        meta_table.add_row(t("skill.info.field.name"), skill_name)
        meta_table.add_row(t("skill.info.field.origin"), origin)
        meta_table.add_row(t("skill.info.field.generation"), generation)
        meta_table.add_row(t("skill.info.field.status"), enabled_label)
        meta_table.add_row(t("skill.info.field.tools"), tools_label)
        meta_table.add_row(t("skill.info.field.desc"), desc)
        ctx.console.print(Panel(meta_table, title=t("skill.info.basic_title", name=skill_name), border_style="#F97316"))

        advice_raw = str(report.get("advice") or "").strip()
        advice_text = localize_skill_advice(advice_raw) or "—"

        health_table = Table(title=t("skill.info.health_title"), border_style="#3A3F47")
        health_table.add_column(t("skill.info.col.selections_full"), justify="right", no_wrap=True)
        health_table.add_column(t("skill.info.col.effective"), justify="right", no_wrap=True)
        health_table.add_column(t("skill.info.col.applied"), justify="right", no_wrap=True)
        health_table.add_column(t("skill.info.col.completion"), justify="right", no_wrap=True)
        health_table.add_column(t("skill.info.col.fallback"), justify="right", no_wrap=True)
        health_table.add_column(t("skill.info.col.trend"), no_wrap=True)
        health_table.add_row(
            str(report.get("window_selections", 0)),
            f"{float(report.get('effective_rate', 0.0)):.0%}",
            f"{float(report.get('applied_rate', 0.0)):.0%}",
            f"{float(report.get('completion_rate', 0.0)):.0%}",
            f"{float(report.get('fallback_rate', 0.0)):.0%}",
            _format_skill_trend(str(report.get("trend") or "")),
        )
        ctx.console.print(health_table)
        ctx.console.print(
            Text.assemble(
                (f"{t('skill.info.col.advice')}: ", "bold #F97316"),
                (advice_text, "#F2F2EE"),
            )
        )

        if report.get("recent_evolutions"):
            evo_table = Table(title=t("skill.info.evo_title"), border_style="#3A3F47")
            evo_table.add_column(t("skill.info.evo.time"), style="#9CA3AF", no_wrap=True)
            evo_table.add_column(t("skill.info.evo.type"), style="#F97316")
            evo_table.add_column(t("skill.info.evo.trigger"))
            evo_table.add_column(t("skill.info.evo.score"), justify="right")
            evo_table.add_column(t("skill.info.evo.decision"))
            for row in report["recent_evolutions"]:
                evo_table.add_row(
                    _format_ts(row.get("timestamp")),
                    str(row.get("evolution_type") or "-"),
                    str(row.get("trigger") or "-"),
                    f"{float(row.get('eval_score', 0.0)):.2f}",
                    str(row.get("gate_decision") or "-"),
                )
            ctx.console.print(evo_table)

        if report.get("recent_evals"):
            eval_table = Table(title=t("skill.info.eval_title"), border_style="#3A3F47")
            eval_table.add_column(t("skill.info.eval.time"), style="#9CA3AF", no_wrap=True)
            eval_table.add_column(t("skill.info.eval.task"), style="#F97316")
            eval_table.add_column(t("skill.info.eval.applied"))
            eval_table.add_column(t("skill.info.eval.deviation"))
            for j in report["recent_evals"]:
                applied_text = (
                    Text(t("skill.info.eval.yes"), style="#22C55E")
                    if j.get("skill_applied")
                    else Text(t("skill.info.eval.no"), style="#EF4444")
                )
                eval_table.add_row(
                    _format_ts(j.get("timestamp")),
                    str(j.get("task_id") or "-"),
                    applied_text,
                    str(j.get("deviation_note") or "—"),
                )
            ctx.console.print(eval_table)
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
        msg = _gateway_error_msg(
            ctx.gateway, f"Gateway unreachable — cannot verify skill '{arg}'"
        )
        ctx.console.print(f"[red]{msg}[/red]")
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
            msg = _gateway_error_msg(
                ctx.gateway, "Gateway unreachable — failed to list MCP servers"
            )
            ctx.console.print(f"[red]{msg}[/red]")
            return
        if not data.get("enabled", True):
            ctx.console.print("[dim]MCP module not enabled[/dim]")
            return
        servers = list(data.get("servers") or [])
        if not servers:
            ctx.console.print("[dim]No MCP servers configured[/dim]")
            return
        ctx.console.print("[bold #F2F2EE]MCP servers:[/bold #F2F2EE]")
        for s in servers:
            health_color = "#22C55E" if s.get("health_state") == "healthy" else "#EF4444"
            ctx.console.print(
                f"  [#F97316]{s['name']}[/#F97316] {s['transport']} "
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


def _cmd_memory(ctx: CommandContext) -> None:
    """记忆管理命令：save [n] | consolidate | stats。"""
    arg = ctx.arg.strip()
    if not arg:
        ctx.console.print(f"[yellow]{t('usage./memory')}[/yellow]")
        return
    parts = arg.split(maxsplit=1)
    sub = parts[0].lower()
    rest = parts[1].strip() if len(parts) > 1 else ""

    user_id = str(ctx.state.get("user_id") or "default-user")

    if sub == "save":
        if not rest:
            turns = 1
        else:
            try:
                turns = int(rest)
            except ValueError:
                ctx.console.print(f"[yellow]{t('usage./memory.save')}[/yellow]")
                return
            if turns < 1:
                ctx.console.print(f"[yellow]{t('usage./memory.save')}[/yellow]")
                return
        session_id = ctx.session_id or ctx.state.get("session_id")
        if not session_id:
            ctx.console.print(f"[yellow]{t('memory.no_session')}[/yellow]")
            return
        if ctx.gateway is None:
            ctx.console.print(f"[red]{t('memory.unavailable')}[/red]")
            return
        try:
            res = ctx.gateway.save_memory_turns(
                str(session_id),
                turns=turns,
                user_id=user_id,
            )
        except Exception as exc:
            ctx.console.print(f"[red]{t('memory.save_turns_failed', err=exc)}[/red]")
            return
        if res is None:
            msg = _gateway_error_msg(ctx.gateway, t("err.gateway_unreachable"))
            ctx.console.print(f"[red]{msg}[/red]")
            return
        saved_count = int(res.get("saved_count", 0) or 0)
        turns_scanned = int(res.get("turns_scanned", 0) or 0)
        ctx.console.print(
            f"[green]{t('memory.save_turns_ok', turns=turns_scanned, count=saved_count)}[/green]"
        )
        return

    if ctx.gateway is None:
        ctx.console.print(f"[red]{t('memory.unavailable')}[/red]")
        return

    if sub == "consolidate":
        try:
            res = ctx.gateway.consolidate_memory(
                session_id=ctx.session_id,
                user_id=user_id,
                force=True,
            )
        except Exception as exc:
            ctx.console.print(f"[red]{t('memory.consolidate_failed', err=exc)}[/red]")
            return
        if res is None:
            msg = _gateway_error_msg(ctx.gateway, t("err.gateway_unreachable"))
            ctx.console.print(f"[red]{msg}[/red]")
            return
        encoded = int(res.get("encoded_count", 0) or 0)
        consolidated = int(res.get("consolidated", 0) or 0)
        cooled = int(res.get("cooled_count", 0) or 0)
        ctx.console.print(
            f"[green]{t('memory.consolidate_ok', encoded=encoded, consolidated=consolidated, cooled=cooled)}[/green]"
        )
        return

    if sub == "stats":
        try:
            stats = ctx.gateway.memory_stats(user_id=user_id)
        except Exception as exc:
            ctx.console.print(f"[red]{t('memory.stats_failed', err=exc)}[/red]")
            return
        if stats is None:
            msg = _gateway_error_msg(ctx.gateway, t("err.gateway_unreachable"))
            ctx.console.print(f"[red]{msg}[/red]")
            return
        total = int(stats.get("total", 0) or 0)
        hot = int(stats.get("hot", 0) or 0)
        cold = int(stats.get("cold", 0) or 0)
        forgotten = int(stats.get("forgotten", 0) or 0)
        consolidation = int(stats.get("consolidation", 0) or 0)
        if stats.get("tiered") is False or (total > 0 and hot == 0 and cold == 0):
            ctx.console.print(
                f"[bold]{t('memory.stats_single', total=total, forgotten=forgotten, consolidation=consolidation)}[/bold]"
            )
        else:
            ctx.console.print(
                f"[bold]{t('memory.stats_tiered', total=total, hot=hot, cold=cold, forgotten=forgotten, consolidation=consolidation)}[/bold]"
            )
        return

    if sub == "recall":
        if not rest:
            ctx.console.print(f"[yellow]{t('usage./memory.recall')}[/yellow]")
            return
        try:
            res = ctx.gateway.recall_memory(q=rest, user_id=user_id, top_k=5)
        except Exception as exc:
            ctx.console.print(f"[red]{t('memory.recall_failed', err=exc)}[/red]")
            return
        if res is None:
            msg = _gateway_error_msg(ctx.gateway, t("err.gateway_unreachable"))
            ctx.console.print(f"[red]{msg}[/red]")
            return
        items = res.get("items") or []
        if not items:
            ctx.console.print(f"[dim]{t('memory.recall_empty', query=rest)}[/dim]")
            return
        ctx.console.print(f"[bold #F97316]{t('memory.recall_header', count=len(items))}[/bold #F97316]")
        for item in items:
            mtype = str(item.get("type", "episodic"))
            score = float(item.get("score", 0.0) or 0.0)
            sim = float(item.get("similarity", 0.0) or 0.0)
            strength = float(item.get("strength", 0.0) or 0.0)
            content = str(item.get("content", "")).replace("\n", " ").strip()
            ctx.console.print(
                f"  [#22C55E]{score:.2f}[/#22C55E] "
                f"[dim](sim={sim:.2f} str={strength:.2f})[/dim] "
                f"[#F97316][{mtype}][/#F97316] {content}",
                highlight=False,
            )
        return

    ctx.console.print(f"[yellow]{t('usage./memory')}[/yellow]")


def _cmd_lang(ctx: CommandContext) -> None:
    """切换界面语言：/lang [zh|en]（省略时在 zh 与 en 间切换）。"""
    arg = ctx.arg.strip().lower()
    if not arg:
        target = "en" if get_locale() == "zh" else "zh"
    elif arg in ("zh", "en"):
        target = arg
    else:
        ctx.console.print(f"[yellow]{t('usage./lang')}[/yellow]")
        return

    env_path = Path(__file__).resolve().parents[4] / ".env"
    persist_path = env_path if env_path.parent.exists() else None
    new_locale = set_locale(target, persist_env_path=persist_path)
    _sync_registry_descriptions()
    ctx.state["pending_locale_change"] = new_locale
    label = t(f"lang.label.{new_locale}")
    ctx.console.print(f"[green]{t('lang.switched', label=label, locale=new_locale)}[/green]")


# ---- 模块级 registry：注册全部 builtin 命令 ----

_registry = CommandRegistry()
_registry.register(CommandSpec("/help", t("cmd./help.desc"), _cmd_help))
_registry.register(CommandSpec("/expert", t("cmd./expert.desc"), _cmd_expert))
_registry.register(CommandSpec("/default", t("cmd./default.desc"), _cmd_default))
_registry.register(CommandSpec("/report", t("cmd./report.desc"), _cmd_report))
_registry.register(CommandSpec("/guide", t("cmd./guide.desc"), _cmd_guide))
_registry.register(CommandSpec("/tools", t("cmd./tools.desc"), _cmd_tools))
_registry.register(CommandSpec("/model", t("cmd./model.desc"), _cmd_model))
_registry.register(CommandSpec("/prompt", t("cmd./prompt.desc"), _cmd_prompt))
_registry.register(CommandSpec("/rounds", t("cmd./rounds.desc"), _cmd_rounds))
_registry.register(CommandSpec("/effort", t("cmd./effort.desc"), _cmd_effort))
_registry.register(CommandSpec("/window", t("cmd./window.desc"), _cmd_window))
_registry.register(CommandSpec("/skill", t("cmd./skill.desc"), _cmd_skill))
_registry.register(CommandSpec("/mcp", t("cmd./mcp.desc"), _cmd_mcp))
_registry.register(CommandSpec("/memory", t("cmd./memory.desc"), _cmd_memory))
_registry.register(CommandSpec("/lang", t("cmd./lang.desc"), _cmd_lang))
_registry.register(
    CommandSpec("/subagent", t("cmd./subagent.desc"), _cmd_subagent, expert_only=True)
)
_registry.register(
    CommandSpec("/pi", t("cmd./pi.desc"), _cmd_pi, expert_only=True)
)


def get_registry() -> CommandRegistry:
    """供 ``main.py`` / ``tui/app.py`` 构造 ``SlashCommandCompleter`` 时获取注册表实例。"""
    _sync_registry_descriptions()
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
    if spec.expert_only and state.get("mode") != "expert":
        console.print(f"[yellow]{t('cmd.expert_only_required', cmd=spec.name)}[/yellow]")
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
