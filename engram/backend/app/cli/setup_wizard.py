"""首次启动配置向导 — 检测 .env 不存在时引导用户完成最小配置。

设计原则：
- 接口小：ensure_config(project_root) → bool，一个入口
- 不依赖 .env（向导运行前 .env 不存在，不能读 env）
- 用 rich 渲染 + input() 交互，不引入新依赖
- 生成的 .env 从 .env.example 模板填充，保证字段完整
"""
from __future__ import annotations

import re
import threading
from pathlib import Path

from rich.console import Console
from rich.panel import Panel
from rich.text import Text

_console = Console()


def ensure_config(project_root: Path) -> bool:
    """检查 .env 是否存在，不存在则启动交互式配置向导。

    Docker 模式下 env_file 注入环境变量但容器内无 .env 文件——
    若已检测到任意 provider API key 在环境变量中，跳过向导。

    Returns:
        True = 配置已就绪（文件存在 / env 已注入 / 刚创建），False = 用户取消
    """
    env_path = project_root / ".env"
    if env_path.exists():
        return True
    # Docker env_file 模式：env 变量已注入但 .env 文件不在容器内
    if _has_any_provider_key():
        return True
    return _run_wizard(project_root, env_path)


def _has_any_provider_key() -> bool:
    """检查环境变量中是否已有任意 provider 的 API key。"""
    import os
    from engram.backend.agents.config.provider_profile import PROVIDER_PROFILES

    for profile in PROVIDER_PROFILES:
        if profile.name == "fake":
            continue
        if os.environ.get(profile.env_key, "").strip():
            return True
    return False


def _run_wizard(project_root: Path, env_path: Path) -> bool:
    """交互式配置向导主流程。"""
    # 延迟导入，避免在已有 .env 时加载 provider_profile
    from engram.backend.agents.config.provider_profile import PROVIDER_PROFILES

    _console.print(Panel(
        Text("Welcome to Engram\n", justify="center", style="bold cyan")
        + Text("首次使用需要配置 LLM API Key。本向导将帮你生成 .env 配置文件。\n", justify="center", style="dim")
        + Text("按 Ctrl+C 可随时取消。", justify="center", style="dim"),
        border_style="cyan",
    ))

    # 可选 provider（排除 fake）
    selectable = [p for p in PROVIDER_PROFILES if p.name != "fake"]

    configs: dict[str, dict[str, str]] = {}  # provider_name → {api_key, base_url, model}

    try:
        while True:
            _console.print("\n[bold]可用 LLM Provider:[/bold]")
            for i, p in enumerate(selectable, 1):
                marker = "[green]✓[/green]" if p.name in configs else " "
                default_tag = " [dim](默认)[/dim]" if p.is_default else ""
                model_hint = p.default_model or "自定义三字段"
                _console.print(f"  {marker} [{i}] [cyan]{p.name}[/cyan]{default_tag} — {model_hint}")

            choice = input("\n选择 provider 编号（回车跳过）: ").strip()
            if not choice:
                if not configs:
                    _console.print("[yellow]至少配置一个 provider。[/yellow]")
                    continue
                break
            try:
                idx = int(choice) - 1
                profile = selectable[idx]
            except (ValueError, IndexError):
                _console.print("[red]无效选择。[/red]")
                continue

            if profile.name == "custom":
                # custom：三字段全必填（空值重问）
                key = _ask_required("输入 custom API Key: ")
                base_url = _ask_required("输入 custom Base URL（如 https://relay.example.com/v1）: ")
                model = _ask_required("输入 custom Model ID: ")
                configs[profile.name] = {
                    "api_key": key, "base_url": base_url, "model": model,
                }
                _console.print(f"[green]✓ {profile.name} 已配置[/green]")
            else:
                # 非 custom：API Key 必填（空值重问）；Model 选填（回车=默认）
                key = _ask_required(f"输入 {profile.name} API Key: ")
                model = input(
                    f"{profile.name} Model ID（回车={profile.default_model}）: "
                ).strip()
                configs[profile.name] = {
                    "api_key": key,
                    "base_url": "",  # 渲染时写 profile 默认值
                    "model": model,  # 空=运行时默认
                }
                _console.print(f"[green]✓ {profile.name} 已配置[/green]")

            more = input("\n继续添加其他 provider？(y/N): ").strip().lower()
            if more != "y":
                break

        # 可选功能
        _console.print("\n[bold]可选功能（回车=跳过）:[/bold]")
        skill_enabled = _ask_yes_no("启用 Skill 系统？", default=False)
        mcp_enabled = _ask_yes_no("启用 MCP 工具？", default=False)
        sandbox = _ask_sandbox()

        # 生成 .env
        content = _build_env_content(project_root, configs, skill_enabled, mcp_enabled, sandbox)
        env_path.write_text(content, encoding="utf-8")

        _console.print(f"\n[green]✓ 配置文件已生成: {env_path}[/green]")
        _console.print("[dim]后续可通过编辑 .env 修改配置，或删除 .env 重新运行向导。[/dim]\n")
        return True

    except (KeyboardInterrupt, EOFError):
        _console.print("\n[yellow]配置已取消。[/yellow]")
        return False


def _ask_required(prompt: str) -> str:
    """必填追问：空值重新问（回车不跳过）。"""
    while True:
        value = input(prompt).strip()
        if value:
            return value
        _console.print("[yellow]此项必填，请输入后回车。[/yellow]")


def _ask_yes_no(prompt: str, default: bool = False) -> bool:
    """是/否提问，回车取默认值。"""
    hint = "Y/n" if default else "y/N"
    raw = input(f"{prompt} ({hint}): ").strip().lower()
    if not raw:
        return default
    return raw in ("y", "yes")


def _ask_sandbox() -> str:
    """沙箱配置选择。返回 provider 路径或空串。"""
    _console.print("  [1] Local — 本机进程（开发调试）")
    _console.print("  [2] Docker — 容器隔离（需 Docker）")
    _console.print("  [回车] 不启用")
    choice = input("选择沙箱模式: ").strip()
    if choice == "1":
        return "engram.backend.agents.sandbox.local.local_sandbox_provider:LocalSandboxProvider"
    if choice == "2":
        return "engram.backend.agents.sandbox.docker.docker_sandbox_provider:DockerSandboxProvider"
    return ""


def _build_env_content(
    project_root: Path,
    configs: dict[str, dict[str, str]],
    skill: bool,
    mcp: bool,
    sandbox: str,
    gateway_auth_token: str | None = None,
) -> str:
    """从模板 .env.example 读取，填充用户输入的值，生成 .env 内容。"""
    template_path = project_root / ".env.example"
    if template_path.exists():
        lines = template_path.read_text(encoding="utf-8").splitlines()
    else:
        lines = _MINIMAL_TEMPLATE.splitlines()

    # 构建 key→value 覆盖映射（大写 env 变量名）
    # 三字段口径（trim-providers-custom-endpoint）：每个配置的 provider 写
    # API_KEY（用户值）+ BASE_URL（用户值或 profile 默认值，显式）
    # + MODEL（用户值或空=运行时默认）。
    overrides: dict[str, str] = {}
    for provider_name, cfg in configs.items():
        prefix = provider_name.upper()
        if cfg["api_key"]:
            overrides[f"{prefix}_API_KEY"] = cfg["api_key"]
        base_url = cfg.get("base_url") or ""
        if not base_url:
            from engram.backend.agents.config.provider_profile import get_provider_profile

            profile = get_provider_profile(provider_name)
            base_url = (profile.default_base_url if profile else None) or ""
        if base_url:
            overrides[f"{prefix}_BASE_URL"] = base_url
        if cfg.get("model"):
            overrides[f"{prefix}_MODEL"] = cfg["model"]
        else:
            # MODEL 留空=运行时默认（显式空行，模板三字段成组口径）
            overrides[f"{prefix}_MODEL"] = ""

    # 统一 PostgreSQL 持久层（与 `engram init` 口径一致，避免首次启动触发 fail-fast）
    overrides["ENGRAM_PG_DSN"] = _DEFAULT_PG_DSN

    # Gateway 访问令牌（未传或为空时自动生成 256-bit 随机令牌）
    resolved_token = (gateway_auth_token or "").strip()
    if not resolved_token:
        from engram.backend.app.gateway.auth import generate_auth_token

        resolved_token = generate_auth_token()
    overrides["ENGRAM_GATEWAY_AUTH_TOKEN"] = resolved_token

    # 功能开关
    overrides["ENGRAM_SKILL_ENABLED"] = "true" if skill else "false"
    overrides["ENGRAM_MCP_ENABLED"] = "true" if mcp else "false"
    if sandbox:
        overrides["ENGRAM_SANDBOX_USE"] = sandbox

    # 逐行替换：找到 KEY= 行，用 override 值替换
    result: list[str] = []
    replaced: set[str] = set()
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in overrides:
                result.append(f"{key}={overrides[key]}")
                replaced.add(key)
                continue
        result.append(line)
    # 模板收敛后（simplify-configuration）可能不再包含向导选项的键；
    # 追加缺失项，保证向导选择仍然生效。
    for key, value in overrides.items():
        if key not in replaced:
            result.append(f"{key}={value}")
    return "\n".join(result) + "\n"


_DEFAULT_PG_DSN = "postgresql://engram:engram@localhost:5432/engram"

# 最小模板（.env.example 不存在时的 fallback）
_MINIMAL_TEMPLATE = f"""\
# Engram .env
DEEPSEEK_API_KEY=
DEEPSEEK_BASE_URL=https://api.deepseek.com
ENGRAM_PG_DSN={_DEFAULT_PG_DSN}
ENGRAM_GATEWAY_AUTH_TOKEN=
ENGRAM_SKILL_ENABLED=false
ENGRAM_MCP_ENABLED=false
ENGRAM_SANDBOX_USE=
"""


_ENV_WRITE_LOCK = threading.Lock()
_ENV_LINE_KEY_RE = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")
_NEEDS_QUOTE_CHARS = set("# \t\"'$\\")


def _format_env_value(value: str) -> str:
    """Safely format a .env value, quoting whenever special characters are present."""
    clean = str(value).replace("\r", "").replace("\n", "")
    if clean and any(ch in _NEEDS_QUOTE_CHARS for ch in clean):
        escaped = clean.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return clean


def update_env_file(env_path: Path, overrides: dict[str, str], *, create: bool = False) -> None:
    """更新 .env 文件中指定 key 的值，保留其他行原样。

    供 TUI 配置面板（Ctrl+B）、Gateway PUT /config 与 /guide 向导调用：
    读取当前 .env → 安全转义替换 KEY= 行（含 export KEY=）→ 原地写回（兼容 Docker bind mount）。
    """
    with _ENV_WRITE_LOCK:
        if not env_path.exists():
            if not create:
                return
            env_path.parent.mkdir(parents=True, exist_ok=True)
            env_path.write_text("", encoding="utf-8")
        lines = env_path.read_text(encoding="utf-8").splitlines()
        result: list[str] = []
        replaced: set[str] = set()
        for line in lines:
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                m = _ENV_LINE_KEY_RE.match(stripped)
                if m:
                    key = m.group(1)
                    if key in overrides:
                        result.append(f"{key}={_format_env_value(overrides[key])}")
                        replaced.add(key)
                        continue
            result.append(line)
        if create:
            for key, value in overrides.items():
                if key not in replaced:
                    result.append(f"{key}={_format_env_value(value)}")
        env_path.write_text("\n".join(result) + "\n", encoding="utf-8")

