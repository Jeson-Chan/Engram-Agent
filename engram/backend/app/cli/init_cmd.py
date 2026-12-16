"""`engram init` — write-time 环境推断，生成显式 `.env`。

行为契约（openspec change simplify-configuration）：
- 探测宿主机环境（Docker/PG/Redis/Node），把结论写成显式键值；
  运行时只读这些值，不做任何感知或推断。
- 只问 3 把密钥/令牌（LLM、Tavily 可选、Gateway 访问令牌可回车自动生成）+ 2 个授权问题（MCP、沙箱）。
- 权力授予类功能（MCP、沙箱）默认关闭：依赖齐备也绝不自动开启。
- 只读类功能（记忆、Skill、Web）由 init 依探测结论自动写入启用键。
- 已有 `.env` 默认不重写；`--force` 才重新生成（先备份为 `.env.bak`）。
"""
from __future__ import annotations

import datetime as _dt
import shutil
from pathlib import Path
from typing import Callable, Mapping

from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from engram.backend.app.cli.probes import ProbeResult, probe_all

LOCAL_SANDBOX = (
    "engram.backend.agents.sandbox.local.local_sandbox_provider:LocalSandboxProvider"
)
DOCKER_SANDBOX = (
    "engram.backend.agents.sandbox.docker.docker_sandbox_provider:DockerSandboxProvider"
)

InFn = Callable[[str], str]


def _ask_yes_no(input_fn: InFn, prompt: str, default: bool = False) -> bool:
    hint = "Y/n" if default else "y/N"
    raw = input_fn(f"{prompt} ({hint}): ").strip().lower()
    if not raw:
        return default
    return raw in ("y", "yes", "是")


def _ask_provider(input_fn: InFn, console: Console) -> tuple[str, str, str, str | None]:
    """问 LLM provider 与字段（返回 name, api_key, model, base_url）。

    口径（trim-providers-custom-endpoint）：
    - 非 custom：API Key 必填（空值重问）；Model ID 选填（回车=默认，
      返回空串）；不问 Base URL（渲染时写 profile 默认值）→ base_url=None。
    - custom：API Key、Base URL、Model 三字段全必填（空值重问）。
    """
    from engram.backend.agents.config.provider_profile import PROVIDER_PROFILES

    selectable = [p for p in PROVIDER_PROFILES if p.name != "fake"]
    default = next((p for p in selectable if p.is_default), selectable[0])
    console.print("\n[bold]LLM Provider[/bold]（密钥稍后可改，其他 provider 见 docs/configuration.md）")
    for i, profile in enumerate(selectable, 1):
        default_tag = " [dim](默认)[/dim]" if profile is default else ""
        model_hint = profile.default_model or "自定义"
        console.print(f"  [{i}] [cyan]{profile.name}[/cyan]{default_tag} — {model_hint}")

    raw = input_fn(f"选择 provider 编号（回车={default.name}）: ").strip()
    profile = default
    if raw:
        try:
            profile = selectable[int(raw) - 1]
        except (ValueError, IndexError):
            console.print(f"[yellow]无效编号，使用默认 {default.name}。[/yellow]")

    if profile.name == "custom":
        # custom：三字段全必填（空值重问）
        key = _ask_required(input_fn, console, "custom API Key: ")
        base_url = _ask_required(input_fn, console, "custom Base URL（如 https://relay.example.com/v1）: ")
        model = _ask_required(input_fn, console, "custom Model ID: ")
        return profile.name, key, model, base_url

    # 非 custom：API Key 必填（空值重问）；Model 选填（回车=默认）
    key = _ask_required(input_fn, console, f"{profile.name} API Key: ")
    model = input_fn(
        f"{profile.name} Model ID（回车={profile.default_model}）: "
    ).strip()
    return profile.name, key, model, None


def _ask_required(input_fn: InFn, console: Console, prompt: str) -> str:
    """必填追问：空值重新问（回车不跳过）。"""
    while True:
        value = input_fn(prompt).strip()
        if value:
            return value
        console.print("[yellow]此项必填，请输入后回车。[/yellow]")


def _ask_gateway_auth_token(input_fn: InFn, console: Console) -> str:
    """询问 Gateway 访问令牌；直接回车采用自动生成的 256-bit 随机令牌。"""
    from engram.backend.app.gateway.auth import generate_auth_token

    raw = input_fn(
        "Gateway 访问令牌 ENGRAM_GATEWAY_AUTH_TOKEN（回车=自动生成 256-bit 随机令牌）: "
    ).strip()
    if raw:
        return raw
    token = generate_auth_token()
    console.print("[green]✓ 已自动生成 256-bit Gateway 访问令牌（写入 .env）。[/green]")
    return token


def _ask_sandbox(
    input_fn: InFn,
    console: Console,
    probes: Mapping[str, ProbeResult],
) -> str:
    """授权沙箱并选择模式；返回 provider 路径或空串。"""
    if not _ask_yes_no(
        input_fn,
        "启用沙箱（权力授予：允许在宿主机/容器执行命令）？",
        default=False,
    ):
        return ""
    docker_ok = bool(probes.get("docker") and probes["docker"].available)
    node_ok = bool(probes.get("node") and probes["node"].available)
    if docker_ok:
        console.print("  [1] Local — 宿主机进程（无隔离）")
        console.print("  [2] Docker — 容器隔离（推荐）")
        choice = input_fn("选择沙箱模式（回车=Docker）: ").strip()
        if choice == "1":
            return LOCAL_SANDBOX
        return DOCKER_SANDBOX
    console.print("[yellow]未探测到 Docker daemon，只能使用 Local 沙箱（宿主机 bash，无隔离）。[/yellow]")
    if not node_ok:
        console.print("[yellow]警告：未探测到 Node.js，沙箱内 npm 类工具可能不可用。[/yellow]")
    if _ask_yes_no(input_fn, "仍要启用 Local 沙箱？", default=False):
        return LOCAL_SANDBOX
    return ""


def render_env(
    *,
    provider: str,
    api_key: str,
    model: str = "",
    base_url: str | None = None,
    tavily_key: str,
    gateway_auth_token: str | None = None,
    mcp: bool,
    sandbox_path: str,
    probes: Mapping[str, ProbeResult],
    generated_on: str,
) -> str:
    """把交互答案 + 探测结论渲染成显式 `.env` 文本。

    provider 三字段口径（trim-providers-custom-endpoint）：
    - 非 custom：API_KEY（用户值）+ BASE_URL（profile 默认值，显式）
      + MODEL（用户值或留空——空=运行时回退默认）
    - custom：三键全显式（_ask_provider 已保证全必填）
    """
    phase2 = bool(
        probes.get("pg") and probes["pg"].available
        and probes.get("redis") and probes["redis"].available
    )
    prefix = provider.upper()
    if base_url is None:
        from engram.backend.agents.config.provider_profile import get_provider_profile

        profile = get_provider_profile(provider)
        base_url = (profile.default_base_url if profile else None) or ""

    resolved_token = (gateway_auth_token or "").strip()
    if not resolved_token:
        from engram.backend.app.gateway.auth import generate_auth_token

        resolved_token = generate_auth_token()

    lines: list[str] = [
        f"# Engram .env — generated by `engram init` on {generated_on}.",
        "# Full variable reference: docs/configuration.md",
        "# Secrets are plain text; .env is gitignored. Re-run with --force to regenerate.",
        "",
        "# LLM（provider 三字段：API Key / 端点 / 模型；MODEL 留空=默认值）",
        f"{prefix}_API_KEY={api_key}",
        f"{prefix}_BASE_URL={base_url}",
        f"{prefix}_MODEL={model}",
        "",
        "# Tavily 联网搜索（可选；留空回退 DuckDuckGo）",
        f"TAVILY_API_KEY={tavily_key}" if tavily_key else "# TAVILY_API_KEY=",
        "",
        "# Gateway 访问令牌（Docker 完整版与网关鉴权必填；宿主机与容器共用）",
        f"ENGRAM_GATEWAY_AUTH_TOKEN={resolved_token}",
        "",
        "# 权力授予开关（只有明确同意才开启）",
        f"ENGRAM_MCP_ENABLED={'true' if mcp else 'false'}",
        f"ENGRAM_SANDBOX_USE={sandbox_path}",
    ]
    if sandbox_path == LOCAL_SANDBOX:
        lines.append("ENGRAM_SANDBOX_ALLOW_HOST_BASH=true")
    lines += [
        "",
        "# 探测结论（显式写入；运行时只读这些值，不再探测）",
        "ENGRAM_PG_DSN=postgresql://engram:engram@localhost:5432/engram",
        "ENGRAM_MEMORY_USE=default",
        f"ENGRAM_MEMORY_PHASE2_ENABLED={'true' if phase2 else 'false'}",
        "ENGRAM_SKILL_ENABLED=true",
        "ENGRAM_MULTIAGENT_ENABLED=true",
        "",
        "# ---- 探测详情（注释，仅供人工核对）----",
    ]
    for name in ("docker", "pg", "redis", "node", "mcp_config", "llm", "tavily"):
        result = probes.get(name)
        if result is None:
            continue
        mark = "可用" if result.available else "不可用"
        lines.append(f"# {name}: {mark} — {result.detail}")
    lines.append("# Docker compose 部署会自动覆写 ENGRAM_PG_DSN / ENGRAM_REDIS_URL 为容器内地址。")
    lines.append("")
    return "\n".join(lines)


def _print_probe_table(console: Console, probes: Mapping[str, ProbeResult]) -> None:
    table = Table(title="环境探测", show_lines=False)
    table.add_column("探测项", style="cyan")
    table.add_column("结果")
    table.add_column("说明")
    for name in ("docker", "pg", "redis", "node", "mcp_config", "llm", "tavily"):
        result = probes.get(name)
        if result is None:
            continue
        state = "[green]可用[/green]" if result.available else "[yellow]不可用[/yellow]"
        table.add_row(name, state, result.detail)
    console.print(table)


def run_init(
    project_root: Path,
    *,
    force: bool = False,
    input_fn: InFn = input,
    console: Console | None = None,
    probes: Mapping[str, ProbeResult] | None = None,
    generated_on: str | None = None,
) -> int:
    """`engram init` 主流程。返回进程退出码。"""
    console = console or Console()
    env_path = Path(project_root) / ".env"

    if env_path.exists() and not force:
        console.print(
            "[yellow].env 已存在，未做任何修改。[/yellow]\n"
            "[dim]重新生成请运行 engram init --force（原文件备份为 .env.bak）。[/dim]"
        )
        return 0

    probe_results = probes if probes is not None else probe_all(Path(project_root))

    console.print(Panel(
        Text("Engram init\n", justify="center", style="bold cyan")
        + Text("探测本机环境，只问密钥与授权；结论写成显式 .env。", justify="center", style="dim")
        + Text("按 Ctrl+C 可随时取消。", justify="center", style="dim"),
        border_style="cyan",
    ))
    _print_probe_table(console, probe_results)

    try:
        provider, api_key, model, base_url = _ask_provider(input_fn, console)
        tavily_key = input_fn("Tavily API Key（可选，回车跳过）: ").strip()
        gateway_auth_token = _ask_gateway_auth_token(input_fn, console)

        console.print("\n[bold]授权[/bold]（默认关闭；依赖齐备也不会自动开启）")
        mcp = _ask_yes_no(
            input_fn,
            "启用 MCP 工具（权力授予：可执行任意 npm 包代码）？",
            default=False,
        )
        if mcp and not (probe_results.get("mcp_config") and probe_results["mcp_config"].available):
            console.print(
                "[yellow]MCP 配置文件缺失；doctor 会将 MCP 标记为 broken，"
                "直到你创建 .engram/mcp_servers.yaml。[/yellow]"
            )
        sandbox_path = _ask_sandbox(input_fn, console, probe_results)
    except (KeyboardInterrupt, EOFError):
        console.print("\n[yellow]已取消，未写入 .env。[/yellow]")
        return 1

    content = render_env(
        provider=provider,
        api_key=api_key,
        model=model,
        base_url=base_url,
        tavily_key=tavily_key,
        gateway_auth_token=gateway_auth_token,
        mcp=mcp,
        sandbox_path=sandbox_path,
        probes=probe_results,
        generated_on=generated_on or _dt.date.today().isoformat(),
    )

    if env_path.exists():
        backup = env_path.with_name(".env.bak")
        shutil.copy2(env_path, backup)
        console.print(f"[dim]原 .env 已备份到 {backup.name}[/dim]")
    env_path.write_text(content, encoding="utf-8")

    console.print(f"\n[green]✓ 已生成 {env_path}[/green]")
    if probe_results.get("docker") and probe_results["docker"].available:
        console.print(
            "[bold]下一步:[/bold] docker compose up -d && engram doctor && engram --gateway-url http://127.0.0.1:8000"
            " [dim]（或 docker compose run --rm agent）[/dim]"
        )
    else:
        console.print(
            "[bold]未探测到 Docker：[/bold]请确保本地 PostgreSQL 已启动并与 ENGRAM_PG_DSN 匹配"
            "（或安装 Docker 后运行 `docker compose up -d`）。\n"
            "然后运行 `engram doctor` 校验连通性，再用 `engram` 启动 TUI。"
        )
    return 0
