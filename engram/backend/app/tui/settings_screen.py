"""SettingsScreen — Ctrl+B 配置面板（Textual ModalScreen）。

支持切换并编辑任意非 fake LLM Provider（切换时保留内存草稿不丢）、
Tavily 搜索、Skill / MCP / 沙箱模式，以及长期记忆与冷热分层配置。
保存时直写 .env 文件 + load_dotenv reload，变更下轮或重启 Gateway 生效。
"""
from __future__ import annotations

import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from rich.text import Text
from textual import events, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Select, Static, Switch

from engram.backend.agents.config.provider_profile import ProviderProfile
from engram.backend.agents.multiagent.installer.pi_installer import (
    PiCliProbeResult,
    PiInstaller,
    PiInstallResult,
)
from engram.backend.app.i18n import get_locale, set_locale, t
from engram.backend.app.tui import theme
from engram.backend.app.tui.env_schema import (
    DEFAULT_MULTIAGENT_MAX_CONCURRENT,
    DEFAULT_MULTIAGENT_TOOL_GROUPS,
    DEFAULT_PG_DSN,
    DEFAULT_PHASE2_TURNS,
    DEFAULT_REDIS_URL,
    DEFAULT_WORKSPACE_MOUNT_TARGET,
    LOCAL_SANDBOX_PROFILE_OPTIONS,
    PI_PROVIDER_OPTIONS,
    PI_THINKING_OPTIONS,
    SANDBOX_OPTIONS,
    editable_provider_profiles,
    is_docker_env,
)


class SettingsScreen(ModalScreen[bool]):
    """配置面板 — Ctrl+B 打开，统一编辑本机 .env 配置。"""

    BINDINGS = [
        Binding("escape", "dismiss_panel", "Close", show=False, priority=True),
        Binding("ctrl+s", "save", "Save", show=True),
    ]

    DEFAULT_CSS = f"""
    SettingsScreen {{
        align: center middle;
        background: {theme.BG} 65%;
    }}
    #settings-box {{
        width: 92;
        max-width: 94%;
        height: 86%;
        background: {theme.SURFACE};
        border: heavy {theme.BORDER};
        padding: 1 2;
    }}
    #settings-title {{
        color: {theme.ACCENT_BRAND};
        text-align: center;
        margin-bottom: 1;
    }}
    #settings-scroll {{
        height: 1fr;
    }}
    .settings-section {{
        height: auto;
        margin-bottom: 1;
        padding: 0 1 1 1;
        border-bottom: solid {theme.BORDER_SUBTLE};
    }}
    .section-title {{
        color: {theme.ACCENT_BRAND};
        height: 1;
        margin-bottom: 0;
    }}
    .field-label {{
        color: {theme.TEXT_SECONDARY};
        width: 24;
        height: auto;
    }}
    .field-input {{
        width: 1fr;
        height: 3;
        border: solid {theme.BORDER};
        background: {theme.BG};
    }}
    .field-input:focus {{
        border: solid {theme.BORDER_FOCUS};
    }}
    .toggle-row {{
        height: 3;
        align: left middle;
        margin: 0 0 0 2;
    }}
    .pi-cli-row {{
        height: auto;
        min-height: 3;
        align: left middle;
        margin: 0 0 1 2;
    }}
    #pi-cli-status {{
        width: 1fr;
        height: auto;
        color: {theme.TEXT_SECONDARY};
    }}
    #pi-install-btn {{
        height: 3;
        min-width: 18;
        margin-left: 1;
    }}
    SettingsScreen #pi-install-progress {{
        height: auto;
        color: {theme.TEXT_SECONDARY};
        margin: 0 0 1 2;
    }}
    SettingsScreen Select {{
        width: 1fr;
        height: 3;
    }}
    .docker-note {{
        color: {theme.ACCENT_WARN};
        height: auto;
        margin: 0 0 1 2;
    }}
    #settings-scope-note {{
        color: {theme.TEXT_DIM};
        height: auto;
        margin-top: 1;
    }}
    #settings-actions {{
        height: 3;
        align-horizontal: right;
        margin-top: 1;
    }}
    #save-btn {{
        background: {theme.ACCENT_USER};
        color: {theme.TEXT_PRIMARY};
        border: none;
        height: 3;
        min-width: 16;
    }}
    #save-btn:hover {{
        background: {theme.BORDER_FOCUS};
    }}
    """

    def __init__(
        self,
        env_path: Path,
        *,
        pi_probe_fn: Callable[[], PiCliProbeResult] | None = None,
        pi_install_fn: Callable[[], PiInstallResult] | None = None,
    ) -> None:
        super().__init__()
        self._env_path = env_path
        self._custom_probe_fn = pi_probe_fn
        self._custom_install_fn = pi_install_fn
        self._pi_probe_fn: Callable[[], PiCliProbeResult] = (
            pi_probe_fn or self._default_pi_probe
        )
        self._pi_install_fn: Callable[[], PiInstallResult] = (
            pi_install_fn or self._default_pi_install
        )
        self._profiles: list[ProviderProfile] = editable_provider_profiles()
        self._profile_map: dict[str, ProviderProfile] = {p.name: p for p in self._profiles}

        env_file_vals: dict[str, str] = {}
        if env_path.is_file():
            try:
                from dotenv import dotenv_values

                env_file_vals = {
                    k: (v or "")
                    for k, v in dotenv_values(env_path).items()
                    if isinstance(k, str)
                }
            except Exception:
                env_file_vals = {}

        def _read_env(key: str) -> str:
            if key in env_file_vals:
                return (env_file_vals.get(key) or "").strip()
            return (os.environ.get(key) or "").strip()

        self._tracked_string_keys: list[str] = []
        for profile in self._profiles:
            self._tracked_string_keys.extend(
                [profile.env_key, profile.env_base_url, profile.env_model]
            )
        self._tracked_string_keys.extend(
            [
                "TAVILY_API_KEY",
                "ENGRAM_MEMORY_PHASE2_TURNS",
                "ENGRAM_REDIS_URL",
                "ENGRAM_MEMORY_PG_DSN",
                "ENGRAM_MULTIAGENT_MAX_CONCURRENT",
                "ENGRAM_MULTIAGENT_SUBAGENT_TOOL_GROUPS",
                "ENGRAM_MULTIAGENT_PI_API_KEY",
                "ENGRAM_MULTIAGENT_PI_BASE_URL",
                "ENGRAM_MULTIAGENT_PI_MODEL",
                "ENGRAM_SANDBOX_WORKSPACE_MOUNT",
                "ENGRAM_SANDBOX_WORKSPACE_MOUNT_TARGET",
                "ENGRAM_SANDBOX_ALLOWED_COMMANDS",
                "ENGRAM_SANDBOX_BLOCKED_COMMANDS",
            ]
        )

        self._initial_values: dict[str, str] = {
            k: _read_env(k) for k in self._tracked_string_keys
        }
        self._initial_values["ENGRAM_SANDBOX_LOCAL_PROFILE"] = _read_env(
            "ENGRAM_SANDBOX_LOCAL_PROFILE"
        )
        self._initial_values["ENGRAM_MULTIAGENT_PI_PROVIDER"] = _read_env(
            "ENGRAM_MULTIAGENT_PI_PROVIDER"
        )
        self._initial_values["ENGRAM_MULTIAGENT_PI_THINKING"] = _read_env(
            "ENGRAM_MULTIAGENT_PI_THINKING"
        )
        self._initial_values["ENGRAM_MULTIAGENT_SPECIALISTS"] = _read_env(
            "ENGRAM_MULTIAGENT_SPECIALISTS"
        )
        self._initial_values["ENGRAM_SKILL_ENABLED"] = (
            "true" if _read_env("ENGRAM_SKILL_ENABLED").lower() == "true" else "false"
        )
        self._initial_values["ENGRAM_MCP_ENABLED"] = (
            "true" if _read_env("ENGRAM_MCP_ENABLED").lower() == "true" else "false"
        )
        self._initial_values["ENGRAM_MEMORY_PHASE2_ENABLED"] = (
            "true"
            if _read_env("ENGRAM_MEMORY_PHASE2_ENABLED").lower() == "true"
            else "false"
        )
        raw_ma_enabled = _read_env("ENGRAM_MULTIAGENT_ENABLED").lower()
        self._initial_values["ENGRAM_MULTIAGENT_ENABLED"] = (
            "false" if raw_ma_enabled in ("false", "0", "no", "off") else "true"
        )
        self._initial_values["ENGRAM_MEMORY_USE"] = _read_env("ENGRAM_MEMORY_USE")
        self._initial_values["ENGRAM_SANDBOX_USE"] = _read_env("ENGRAM_SANDBOX_USE")
        self._initial_values["ENGRAM_LOCALE"] = (
            _read_env("ENGRAM_LOCALE") or get_locale()
        )

        self._drafts: dict[str, str] = {
            k: self._initial_values[k] for k in self._tracked_string_keys
        }
        self._active_provider: str = self._detect_default_provider()
        self._fields: dict[str, Input] = {}
        self._toggles: dict[str, Switch] = {}
        self._key_input: Input | None = None
        self._url_input: Input | None = None
        self._model_input: Input | None = None
        self._provider_select: Select[str] | None = None
        self._sandbox_select: Select[str] | None = None
        self._sandbox_profile_select: Select[str] | None = None
        self._locale_select: Select[str] | None = None
        self._pi_provider_select: Select[str] | None = None
        self._pi_thinking_select: Select[str] | None = None
        self._pi_install_t0: float = 0.0
        self._pi_anim_tick: int = 0
        self._pi_anim_timer: Any = None

    def _detect_default_provider(self) -> str:
        for profile in self._profiles:
            if self._initial_values.get(profile.env_key):
                return profile.name
            if profile.name == "custom" and (
                self._initial_values.get(profile.env_base_url)
                or self._initial_values.get(profile.env_model)
            ):
                return profile.name
        for profile in self._profiles:
            if profile.is_default:
                return profile.name
        return self._profiles[0].name if self._profiles else "deepseek"

    def compose(self) -> ComposeResult:
        active_profile = self._profile_map[self._active_provider]
        provider_options = [
            (f"{p.name} ({p.default_model or t('settings.custom_endpoint')})", p.name)
            for p in self._profiles
        ]

        sandbox_options: list[tuple[str, str]] = list(SANDBOX_OPTIONS)
        init_sandbox = self._initial_values.get("ENGRAM_SANDBOX_USE", "")
        if init_sandbox not in {val for _label, val in sandbox_options}:
            sandbox_options.append((t("settings.sandbox_custom", val=init_sandbox), init_sandbox))

        with Container(id="settings-box"):
            yield Static(t("settings.title"), id="settings-title")
            with VerticalScroll(id="settings-scroll"):
                # 0. 界面与语言
                with Vertical(classes="settings-section"):
                    yield Static(t("settings.sec0"), classes="section-title")
                    yield Static(t("settings.locale"), classes="field-label")
                    self._locale_select = Select(
                        [("简体中文 (zh)", "zh"), ("English (en)", "en")],
                        value=get_locale(),
                        allow_blank=False,
                        id="locale-select",
                    )
                    yield self._locale_select

                # 1. LLM Provider
                with Vertical(classes="settings-section"):
                    yield Static(t("settings.sec1"), classes="section-title")
                    self._provider_select = Select(
                        provider_options,
                        value=self._active_provider,
                        allow_blank=False,
                        id="provider-select",
                    )
                    yield self._provider_select

                    yield Static(t("settings.api_key"), classes="field-label")
                    self._key_input = Input(
                        value=self._drafts.get(active_profile.env_key, ""),
                        placeholder=f"{active_profile.env_key}",
                        password=True,
                        id="provider-api-key",
                        classes="field-input",
                    )
                    yield self._key_input

                    yield Static(t("settings.base_url"), classes="field-label")
                    self._url_input = Input(
                        value=self._drafts.get(active_profile.env_base_url, ""),
                        placeholder=active_profile.default_base_url or "Base URL",
                        id="provider-base-url",
                        classes="field-input",
                    )
                    yield self._url_input

                    yield Static(t("settings.model"), classes="field-label")
                    self._model_input = Input(
                        value=self._drafts.get(active_profile.env_model, ""),
                        placeholder=active_profile.default_model or "Model ID",
                        id="provider-model",
                        classes="field-input",
                    )
                    yield self._model_input

                # 2. 联网搜索
                with Vertical(classes="settings-section"):
                    yield Static(t("settings.sec2"), classes="section-title")
                    yield Static("TAVILY_API_KEY", classes="field-label")
                    tavily_input = Input(
                        value=self._drafts.get("TAVILY_API_KEY", ""),
                        placeholder=t("settings.tavily_placeholder"),
                        password=True,
                        id="input-TAVILY_API_KEY",
                        classes="field-input",
                    )
                    self._fields["TAVILY_API_KEY"] = tavily_input
                    yield tavily_input

                # 3. 功能与沙箱
                with Vertical(classes="settings-section"):
                    yield Static(t("settings.sec3"), classes="section-title")
                    for label, env_key in (
                        (t("settings.skill_inject"), "ENGRAM_SKILL_ENABLED"),
                        (t("settings.mcp_tools"), "ENGRAM_MCP_ENABLED"),
                    ):
                        val = self._initial_values.get(env_key, "false") == "true"
                        sw = Switch(value=val, id=f"toggle-{env_key}")
                        self._toggles[env_key] = sw
                        with Horizontal(classes="toggle-row"):
                            yield Static(label, classes="field-label")
                            yield sw

                    yield Static(t("settings.sandbox_mode"), classes="field-label")
                    self._sandbox_select = Select(
                        sandbox_options,
                        value=init_sandbox,
                        allow_blank=False,
                        id="sandbox-select",
                    )
                    yield self._sandbox_select

                    init_profile = (
                        self._initial_values.get("ENGRAM_SANDBOX_LOCAL_PROFILE", "").strip()
                        or ("container" if is_docker_env() else "dev")
                    )
                    if init_profile not in {v for _lbl, v in LOCAL_SANDBOX_PROFILE_OPTIONS}:
                        init_profile = "container" if is_docker_env() else "dev"
                    yield Static(t("settings.sandbox_local_profile"), classes="field-label")
                    self._sandbox_profile_select = Select(
                        list(LOCAL_SANDBOX_PROFILE_OPTIONS),
                        value=init_profile,
                        allow_blank=False,
                        id="sandbox-profile-select",
                    )
                    yield self._sandbox_profile_select

                    yield Static(t("settings.sandbox_workspace_mount"), classes="field-label")
                    ws_mount_input = Input(
                        value=self._drafts.get("ENGRAM_SANDBOX_WORKSPACE_MOUNT", ""),
                        placeholder=t("settings.sandbox_workspace_mount_placeholder"),
                        id="input-ENGRAM_SANDBOX_WORKSPACE_MOUNT",
                        classes="field-input",
                    )
                    self._fields["ENGRAM_SANDBOX_WORKSPACE_MOUNT"] = ws_mount_input
                    yield ws_mount_input

                    yield Static(t("settings.sandbox_workspace_target"), classes="field-label")
                    ws_target_input = Input(
                        value=self._drafts.get("ENGRAM_SANDBOX_WORKSPACE_MOUNT_TARGET", ""),
                        placeholder=DEFAULT_WORKSPACE_MOUNT_TARGET,
                        id="input-ENGRAM_SANDBOX_WORKSPACE_MOUNT_TARGET",
                        classes="field-input",
                    )
                    self._fields["ENGRAM_SANDBOX_WORKSPACE_MOUNT_TARGET"] = ws_target_input
                    yield ws_target_input

                    yield Static(t("settings.sandbox_allowed_commands"), classes="field-label")
                    allowed_cmds_input = Input(
                        value=self._drafts.get("ENGRAM_SANDBOX_ALLOWED_COMMANDS", ""),
                        placeholder=t("settings.sandbox_allowed_commands_placeholder"),
                        id="input-ENGRAM_SANDBOX_ALLOWED_COMMANDS",
                        classes="field-input",
                    )
                    self._fields["ENGRAM_SANDBOX_ALLOWED_COMMANDS"] = allowed_cmds_input
                    yield allowed_cmds_input

                    yield Static(t("settings.sandbox_blocked_commands"), classes="field-label")
                    blocked_cmds_input = Input(
                        value=self._drafts.get("ENGRAM_SANDBOX_BLOCKED_COMMANDS", ""),
                        placeholder=t("settings.sandbox_blocked_commands_placeholder"),
                        id="input-ENGRAM_SANDBOX_BLOCKED_COMMANDS",
                        classes="field-input",
                    )
                    self._fields["ENGRAM_SANDBOX_BLOCKED_COMMANDS"] = blocked_cmds_input
                    yield blocked_cmds_input

                # 4. 长期记忆与冷热分层
                with Vertical(classes="settings-section"):
                    yield Static(t("settings.sec4"), classes="section-title")
                    if is_docker_env():
                        yield Static(t("settings.docker_note"), classes="docker-note")
                    mem_on = bool(self._initial_values.get("ENGRAM_MEMORY_USE"))
                    mem_sw = Switch(value=mem_on, id="toggle-ENGRAM_MEMORY_USE")
                    self._toggles["ENGRAM_MEMORY_USE"] = mem_sw
                    with Horizontal(classes="toggle-row"):
                        yield Static(t("settings.long_term_memory"), classes="field-label")
                        yield mem_sw

                    p2_on = self._initial_values.get("ENGRAM_MEMORY_PHASE2_ENABLED") == "true"
                    p2_sw = Switch(value=p2_on, id="toggle-ENGRAM_MEMORY_PHASE2_ENABLED")
                    self._toggles["ENGRAM_MEMORY_PHASE2_ENABLED"] = p2_sw
                    with Horizontal(classes="toggle-row"):
                        yield Static(t("settings.phase2"), classes="field-label")
                        yield p2_sw

                    yield Static(t("settings.phase2_turns"), classes="field-label")
                    turns_input = Input(
                        value=self._drafts.get("ENGRAM_MEMORY_PHASE2_TURNS", ""),
                        placeholder=DEFAULT_PHASE2_TURNS,
                        id="input-ENGRAM_MEMORY_PHASE2_TURNS",
                        classes="field-input",
                    )
                    self._fields["ENGRAM_MEMORY_PHASE2_TURNS"] = turns_input
                    yield turns_input

                    yield Static(t("settings.redis_url"), classes="field-label")
                    redis_input = Input(
                        value=self._drafts.get("ENGRAM_REDIS_URL", ""),
                        placeholder=DEFAULT_REDIS_URL,
                        id="input-ENGRAM_REDIS_URL",
                        classes="field-input",
                    )
                    self._fields["ENGRAM_REDIS_URL"] = redis_input
                    yield redis_input

                    yield Static(t("settings.pg_dsn"), classes="field-label")
                    pg_input = Input(
                        value=self._drafts.get("ENGRAM_MEMORY_PG_DSN", ""),
                        placeholder=DEFAULT_PG_DSN,
                        id="input-ENGRAM_MEMORY_PG_DSN",
                        classes="field-input",
                    )
                    self._fields["ENGRAM_MEMORY_PG_DSN"] = pg_input
                    yield pg_input

                # 5. 多 Agent 并行研究
                with Vertical(classes="settings-section"):
                    yield Static(t("settings.sec5"), classes="section-title")
                    ma_on = self._initial_values.get("ENGRAM_MULTIAGENT_ENABLED", "true") == "true"
                    ma_sw = Switch(value=ma_on, id="toggle-ENGRAM_MULTIAGENT_ENABLED")
                    self._toggles["ENGRAM_MULTIAGENT_ENABLED"] = ma_sw
                    with Horizontal(classes="toggle-row"):
                        yield Static(t("settings.multiagent_enabled"), classes="field-label")
                        yield ma_sw

                    yield Static(t("settings.multiagent_max_concurrent"), classes="field-label")
                    ma_conc_input = Input(
                        value=self._drafts.get("ENGRAM_MULTIAGENT_MAX_CONCURRENT", ""),
                        placeholder=DEFAULT_MULTIAGENT_MAX_CONCURRENT,
                        id="input-ENGRAM_MULTIAGENT_MAX_CONCURRENT",
                        classes="field-input",
                    )
                    self._fields["ENGRAM_MULTIAGENT_MAX_CONCURRENT"] = ma_conc_input
                    yield ma_conc_input

                    yield Static(t("settings.multiagent_tool_groups"), classes="field-label")
                    ma_groups_input = Input(
                        value=self._drafts.get("ENGRAM_MULTIAGENT_SUBAGENT_TOOL_GROUPS", ""),
                        placeholder=DEFAULT_MULTIAGENT_TOOL_GROUPS,
                        id="input-ENGRAM_MULTIAGENT_SUBAGENT_TOOL_GROUPS",
                        classes="field-input",
                    )
                    self._fields["ENGRAM_MULTIAGENT_SUBAGENT_TOOL_GROUPS"] = ma_groups_input
                    yield ma_groups_input

                # 6. Pi Coding Specialist (独立配置与 CLI 安装)
                with Vertical(classes="settings-section"):
                    yield Static(t("settings.sec6"), classes="section-title")
                    with Horizontal(classes="pi-cli-row"):
                        yield Static(t("settings.pi_cli_probing"), id="pi-cli-status")
                        yield Button(t("settings.pi_install_btn"), id="pi-install-btn")
                    progress_widget = Static("", id="pi-install-progress")
                    progress_widget.display = False
                    yield progress_widget

                    init_specialists = self._initial_values.get("ENGRAM_MULTIAGENT_SPECIALISTS", "")
                    if init_specialists.strip().lower() == "none":
                        pi_enabled = False
                    elif init_specialists:
                        pi_enabled = "pi" in [
                            s.strip() for s in init_specialists.split(",") if s.strip()
                        ]
                    else:
                        pi_enabled = True
                    pi_sw = Switch(value=pi_enabled, id="toggle-pi-enabled")
                    self._toggles["pi_enabled"] = pi_sw
                    with Horizontal(classes="toggle-row"):
                        yield Static(t("settings.pi_enabled"), classes="field-label")
                        yield pi_sw

                    pi_provider_options: list[tuple[str, str]] = list(PI_PROVIDER_OPTIONS)
                    init_pi_provider = self._initial_values.get(
                        "ENGRAM_MULTIAGENT_PI_PROVIDER", ""
                    )
                    if init_pi_provider not in {val for _label, val in pi_provider_options}:
                        pi_provider_options.append((init_pi_provider, init_pi_provider))
                    yield Static(t("settings.pi_provider"), classes="field-label")
                    self._pi_provider_select = Select(
                        pi_provider_options,
                        value=init_pi_provider,
                        allow_blank=False,
                        id="pi-provider-select",
                    )
                    yield self._pi_provider_select

                    yield Static(t("settings.pi_api_key"), classes="field-label")
                    pi_key_input = Input(
                        value=self._drafts.get("ENGRAM_MULTIAGENT_PI_API_KEY", ""),
                        placeholder=t("settings.pi_api_key_placeholder"),
                        password=True,
                        id="input-ENGRAM_MULTIAGENT_PI_API_KEY",
                        classes="field-input",
                    )
                    self._fields["ENGRAM_MULTIAGENT_PI_API_KEY"] = pi_key_input
                    yield pi_key_input

                    yield Static(t("settings.pi_base_url"), classes="field-label")
                    pi_url_input = Input(
                        value=self._drafts.get("ENGRAM_MULTIAGENT_PI_BASE_URL", ""),
                        placeholder=t("settings.pi_base_url_placeholder"),
                        id="input-ENGRAM_MULTIAGENT_PI_BASE_URL",
                        classes="field-input",
                    )
                    self._fields["ENGRAM_MULTIAGENT_PI_BASE_URL"] = pi_url_input
                    yield pi_url_input

                    yield Static(t("settings.pi_model"), classes="field-label")
                    pi_model_input = Input(
                        value=self._drafts.get("ENGRAM_MULTIAGENT_PI_MODEL", ""),
                        placeholder=t("settings.pi_model_placeholder"),
                        id="input-ENGRAM_MULTIAGENT_PI_MODEL",
                        classes="field-input",
                    )
                    self._fields["ENGRAM_MULTIAGENT_PI_MODEL"] = pi_model_input
                    yield pi_model_input

                    pi_thinking_options: list[tuple[str, str]] = list(PI_THINKING_OPTIONS)
                    init_pi_thinking = (
                        self._initial_values.get("ENGRAM_MULTIAGENT_PI_THINKING", "") or "medium"
                    )
                    if init_pi_thinking not in {val for _label, val in pi_thinking_options}:
                        pi_thinking_options.append((init_pi_thinking, init_pi_thinking))
                    yield Static(t("settings.pi_thinking"), classes="field-label")
                    self._pi_thinking_select = Select(
                        pi_thinking_options,
                        value=init_pi_thinking,
                        allow_blank=False,
                        id="pi-thinking-select",
                    )
                    yield self._pi_thinking_select

            yield Static(t("settings.scope_note"), id="settings-scope-note")
            with Container(id="settings-actions"):
                yield Button(t("settings.save_btn"), id="save-btn", variant="primary")

    def _default_pi_probe(self) -> PiCliProbeResult:
        """Prefer Gateway /status pi_status when connected, falling back to local probe."""
        gw = getattr(self.app, "_gateway", None) if hasattr(self, "app") else None
        if gw is not None and hasattr(gw, "status"):
            try:
                st = gw.status()
                ma = st.get("multiagent") if isinstance(st, dict) else None
                ps = ma.get("pi_status") if isinstance(ma, dict) else None
                if isinstance(ps, dict):
                    return PiCliProbeResult(
                        installed=bool(ps.get("installed", False)),
                        executable=ps.get("executable"),
                        version=ps.get("version"),
                        npm_available=bool(ps.get("npm_available", False)),
                        npm_path=ps.get("npm_path"),
                    )
            except Exception:
                pass
        return PiInstaller().probe_pi_cli()

    def _default_pi_install(self) -> PiInstallResult:
        """Prefer Gateway POST /multiagent/pi/install when connected, else local install."""
        gw = getattr(self.app, "_gateway", None) if hasattr(self, "app") else None
        if gw is not None and hasattr(gw, "install_pi_cli"):
            try:
                res = gw.install_pi_cli()
                if isinstance(res, dict):
                    return PiInstallResult(
                        ok=bool(res.get("ok", False)),
                        executable=res.get("executable"),
                        version=res.get("version"),
                        error=str(res.get("error") or ""),
                    )
            except Exception as exc:
                return PiInstallResult(
                    ok=False,
                    executable=None,
                    version=None,
                    error=str(exc),
                )
        return PiInstaller().install_sync()

    def on_mount(self) -> None:
        """挂载即聚焦第一个可编辑 Input 并异步探测 Pi CLI 状态。"""
        self._probe_pi_cli_worker()
        if self._key_input is not None:
            self._key_input.focus()
            return
        for field_widget in self._fields.values():
            field_widget.focus()
            return
        for toggle_widget in self._toggles.values():
            toggle_widget.focus()
            return

    def _apply_pi_probe_result(self, probe: PiCliProbeResult) -> None:
        try:
            status_widget = self.query_one("#pi-cli-status", Static)
            install_btn = self.query_one("#pi-install-btn", Button)
        except Exception:
            return

        if probe.installed:
            status_widget.update(
                t(
                    "settings.pi_cli_installed",
                    version=probe.version or "installed",
                    path=probe.executable or "pi",
                )
            )
            install_btn.disabled = True
            install_btn.display = False
        elif probe.npm_available:
            status_widget.update(t("settings.pi_cli_missing_npm_ok"))
            install_btn.label = t("settings.pi_install_btn")
            install_btn.disabled = False
            install_btn.display = True
        else:
            status_widget.update(t("settings.pi_cli_missing_no_npm"))
            install_btn.label = t("settings.pi_install_btn")
            install_btn.disabled = True
            install_btn.display = True

    @work(thread=True, exclusive=True, group="pi-probe")
    def _probe_pi_cli_worker(self) -> None:
        try:
            probe = self._pi_probe_fn()
        except Exception:
            probe = PiCliProbeResult(
                installed=False,
                executable=None,
                version=None,
                npm_available=False,
                npm_path=None,
            )
        try:
            self.app.call_from_thread(self._apply_pi_probe_result, probe)
        except Exception:
            pass

    def on_unmount(self) -> None:
        self._stop_pi_install_anim(None)

    def _tick_pi_install_anim(self) -> None:
        bar_len = 12
        pulse = "[■]" if self._pi_anim_tick % 2 == 0 else "[□]"
        pos = self._pi_anim_tick % bar_len
        active = {(pos + i) % bar_len for i in range(3)}
        elapsed = max(0, int(time.monotonic() - self._pi_install_t0))
        mins, secs = divmod(elapsed, 60)

        txt = Text()
        txt.append(pulse, style=theme.ACCENT_BRAND)
        txt.append(" ")
        for i in range(bar_len):
            if i in active:
                txt.append("▓", style=theme.ACCENT_BRAND)
            else:
                txt.append("░", style=theme.TEXT_DIM)
        txt.append(f" INSTALLING Pi CLI · {mins:02d}:{secs:02d}", style=theme.TEXT_SECONDARY)
        self._pi_anim_tick += 1

        try:
            self.query_one("#pi-install-progress", Static).update(txt)
        except Exception:
            pass

    def _stop_pi_install_anim(self, success: bool | None) -> None:
        timer = getattr(self, "_pi_anim_timer", None)
        self._pi_anim_timer = None
        if timer is not None:
            try:
                timer.stop()
            except Exception:
                pass
        if success is None:
            return
        try:
            progress_widget = self.query_one("#pi-install-progress", Static)
        except Exception:
            return
        if success:
            progress_widget.update(Text("████████████ DONE", style=theme.ACCENT_SUCCESS))
            progress_widget.display = True
        else:
            progress_widget.update("")
            progress_widget.display = False

    def _start_pi_install(self) -> None:
        try:
            btn = self.query_one("#pi-install-btn", Button)
            status_widget = self.query_one("#pi-cli-status", Static)
            progress_widget = self.query_one("#pi-install-progress", Static)
        except Exception:
            return
        self._stop_pi_install_anim(None)
        self._pi_install_t0 = time.monotonic()
        self._pi_anim_tick = 0
        btn.disabled = True
        btn.label = t("settings.pi_installing_btn")
        status_widget.update(t("settings.pi_cli_installing"))
        progress_widget.display = True
        self._tick_pi_install_anim()
        self._pi_anim_timer = self.set_interval(0.18, self._tick_pi_install_anim)
        self._install_pi_cli_worker()

    def _apply_pi_install_result(
        self, res: PiInstallResult, probe: PiCliProbeResult | None
    ) -> None:
        self._stop_pi_install_anim(res.ok)
        try:
            status_widget = self.query_one("#pi-cli-status", Static)
            install_btn = self.query_one("#pi-install-btn", Button)
        except Exception:
            return

        if res.ok:
            effective_probe = probe if (probe and probe.installed) else PiCliProbeResult(
                installed=True,
                executable=res.executable or (probe.executable if probe else None),
                version=res.version or (probe.version if probe else None),
                npm_available=probe.npm_available if probe else True,
                npm_path=probe.npm_path if probe else None,
            )
            self._apply_pi_probe_result(effective_probe)
            try:
                self.app.notify(
                    t("settings.pi_install_success", version=effective_probe.version or "installed"),
                    timeout=6,
                )
            except Exception:
                pass
        else:
            err_msg = res.error or "unknown error"
            status_widget.update(f"[#EF4444]{t('settings.pi_install_failed', error=err_msg)}[/#EF4444]")
            install_btn.label = t("settings.pi_install_btn")
            install_btn.disabled = False
            install_btn.display = True
            try:
                self.app.notify(
                    t("settings.pi_install_failed", error=err_msg),
                    severity="error",
                    timeout=8,
                )
            except Exception:
                pass

    @work(thread=True, exclusive=True, group="pi-install")
    def _install_pi_cli_worker(self) -> None:
        probe: PiCliProbeResult | None = None
        try:
            res = self._pi_install_fn()
            if res.ok:
                try:
                    probe = self._pi_probe_fn()
                except Exception:
                    probe = None
        except Exception as exc:
            res = PiInstallResult(
                ok=False,
                executable=None,
                version=None,
                error=str(exc),
            )
        try:
            self.app.call_from_thread(self._apply_pi_install_result, res, probe)
        except Exception:
            pass

    def _flush_active_provider_draft(self) -> None:
        profile = self._profile_map.get(self._active_provider)
        if profile is None:
            return
        if self._key_input is not None:
            self._drafts[profile.env_key] = self._key_input.value.strip()
        if self._url_input is not None:
            self._drafts[profile.env_base_url] = self._url_input.value.strip()
        if self._model_input is not None:
            self._drafts[profile.env_model] = self._model_input.value.strip()

    def _load_provider_inputs(self, provider_name: str) -> None:
        profile = self._profile_map.get(provider_name)
        if profile is None:
            return
        if self._key_input is not None:
            self._key_input.value = self._drafts.get(profile.env_key, "")
            self._key_input.placeholder = profile.env_key
        if self._url_input is not None:
            self._url_input.value = self._drafts.get(profile.env_base_url, "")
            self._url_input.placeholder = profile.default_base_url or "Base URL"
        if self._model_input is not None:
            self._model_input.value = self._drafts.get(profile.env_model, "")
            self._model_input.placeholder = profile.default_model or "Model ID"

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "provider-select":
            val = event.value
            if val is Select.BLANK or not isinstance(val, str):
                return
            if val == self._active_provider or val not in self._profile_map:
                return
            self._flush_active_provider_draft()
            self._active_provider = val
            self._load_provider_inputs(val)

    def on_click(self, event: events.Click) -> None:
        if event.widget is self:
            self.action_dismiss_panel()

    def action_dismiss_panel(self) -> None:
        self.dismiss(False)

    def action_save(self) -> None:
        self._do_save()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "save-btn":
            self._do_save()
        elif event.button.id == "pi-install-btn":
            self._start_pi_install()

    def _do_save(self) -> None:
        """收集变更项 → 校验字段 → 在线经 Gateway PUT /config 落盘并热生效（离线回退本机 .env）。"""
        from dotenv import load_dotenv
        from engram.backend.app.cli.setup_wizard import update_env_file

        self._flush_active_provider_draft()
        for env_key, widget in self._fields.items():
            self._drafts[env_key] = widget.value.strip()

        for int_key in ("ENGRAM_MEMORY_PHASE2_TURNS", "ENGRAM_MULTIAGENT_MAX_CONCURRENT"):
            raw_int = self._drafts.get(int_key, "").strip()
            if raw_int:
                try:
                    if int(raw_int) < 1:
                        raise ValueError("must be >= 1")
                except ValueError:
                    try:
                        self.app.notify(
                            t("settings.invalid_int", field=int_key),
                            severity="error",
                            timeout=6,
                        )
                    except Exception:
                        pass
                    return

        overrides: dict[str, str] = {}
        for env_key in self._tracked_string_keys:
            cur = self._drafts.get(env_key, "").strip()
            init = self._initial_values.get(env_key, "").strip()
            if cur != init:
                overrides[env_key] = cur

        for env_key in (
            "ENGRAM_SKILL_ENABLED",
            "ENGRAM_MCP_ENABLED",
            "ENGRAM_MEMORY_PHASE2_ENABLED",
            "ENGRAM_MULTIAGENT_ENABLED",
        ):
            sw = self._toggles.get(env_key)
            if sw is not None:
                cur_bool = "true" if sw.value else "false"
                init_bool = self._initial_values.get(env_key, "false")
                if cur_bool != init_bool:
                    overrides[env_key] = cur_bool

        mem_sw = self._toggles.get("ENGRAM_MEMORY_USE")
        if mem_sw is not None:
            mem_cur = "default" if mem_sw.value else ""
            mem_init = self._initial_values.get("ENGRAM_MEMORY_USE", "")
            mem_init_effective = "default" if mem_init else ""
            if mem_cur != mem_init_effective:
                overrides["ENGRAM_MEMORY_USE"] = mem_cur

        if self._sandbox_select is not None:
            sb_val = self._sandbox_select.value
            sb_cur = "" if sb_val is Select.BLANK else str(sb_val).strip()
            sb_init = self._initial_values.get("ENGRAM_SANDBOX_USE", "")
            if sb_cur != sb_init:
                overrides["ENGRAM_SANDBOX_USE"] = sb_cur

        if self._sandbox_profile_select is not None:
            sp_val = self._sandbox_profile_select.value
            default_sp = "container" if is_docker_env() else "dev"
            sp_cur = default_sp if sp_val is Select.BLANK else str(sp_val).strip()
            sp_init = self._initial_values.get("ENGRAM_SANDBOX_LOCAL_PROFILE", "").strip()
            sp_effective = sp_init or default_sp
            if sp_cur != sp_effective:
                overrides["ENGRAM_SANDBOX_LOCAL_PROFILE"] = sp_cur

        if self._pi_provider_select is not None:
            pp_val = self._pi_provider_select.value
            pp_cur = "" if pp_val is Select.BLANK else str(pp_val).strip()
            pp_init = self._initial_values.get("ENGRAM_MULTIAGENT_PI_PROVIDER", "").strip()
            if pp_cur != pp_init:
                overrides["ENGRAM_MULTIAGENT_PI_PROVIDER"] = pp_cur

        if self._pi_thinking_select is not None:
            pt_val = self._pi_thinking_select.value
            pt_cur = "medium" if pt_val is Select.BLANK else str(pt_val).strip()
            pt_init = self._initial_values.get("ENGRAM_MULTIAGENT_PI_THINKING", "").strip()
            pt_init_effective = pt_init or "medium"
            if pt_cur != pt_init_effective:
                overrides["ENGRAM_MULTIAGENT_PI_THINKING"] = pt_cur

        pi_sw = self._toggles.get("pi_enabled")
        if pi_sw is not None:
            init_spec = self._initial_values.get("ENGRAM_MULTIAGENT_SPECIALISTS", "").strip()
            if init_spec.lower() == "none":
                spec_list: list[str] = []
                pi_init_enabled = False
            elif init_spec:
                spec_list = [s.strip() for s in init_spec.split(",") if s.strip()]
                pi_init_enabled = "pi" in spec_list
            else:
                spec_list = ["subagent", "pi"]
                pi_init_enabled = True
            pi_cur = bool(pi_sw.value)
            if pi_cur != pi_init_enabled:
                if pi_cur:
                    if "pi" not in spec_list:
                        spec_list.append("pi")
                else:
                    spec_list = [s for s in spec_list if s != "pi"]
                overrides["ENGRAM_MULTIAGENT_SPECIALISTS"] = (
                    ",".join(spec_list) if spec_list else "none"
                )

        selected_locale = get_locale()
        init_locale = self._initial_values.get("ENGRAM_LOCALE", selected_locale)
        if self._locale_select is not None:
            loc_val = self._locale_select.value
            if loc_val is not Select.BLANK and isinstance(loc_val, str):
                selected_locale = set_locale(loc_val)
                if selected_locale != init_locale:
                    overrides["ENGRAM_LOCALE"] = selected_locale

        if not self._env_path.exists():
            # Creating a brand-new .env: persist non-empty non-container initial selections/inputs
            skip_docker = (
                {"ENGRAM_REDIS_URL", "ENGRAM_MEMORY_PG_DSN", "ENGRAM_SANDBOX_LOCAL_PROFILE"}
                if is_docker_env()
                else set()
            )
            for env_key in self._tracked_string_keys:
                if env_key in skip_docker or env_key in overrides:
                    continue
                cur = self._drafts.get(env_key, "").strip()
                if cur:
                    overrides[env_key] = cur
            if self._sandbox_select is not None and "ENGRAM_SANDBOX_USE" not in overrides:
                sb_val = self._sandbox_select.value
                sb_cur = "" if sb_val is Select.BLANK else str(sb_val).strip()
                if sb_cur:
                    overrides["ENGRAM_SANDBOX_USE"] = sb_cur

        if not overrides:
            set_locale(selected_locale)
            try:
                self.app.notify(t("settings.saved_notice"), timeout=6)
            except Exception:
                pass
            self.dismiss(True)
            return

        gw = getattr(self.app, "_gateway", None) if hasattr(self, "app") else None
        is_remote = bool(getattr(self.app, "_is_remote_gateway", False)) if hasattr(self, "app") else False
        notice_msg = t("settings.saved_notice")
        used_gateway = False

        if gw is not None and not is_remote and hasattr(gw, "update_config"):
            try:
                res = gw.update_config(overrides)
                if isinstance(res, dict) and res.get("ok"):
                    used_gateway = True
                    reloaded = [str(m) for m in (res.get("reloaded") or []) if m]
                    restart_keys = [str(k) for k in (res.get("restart_required_keys") or []) if k]
                    if restart_keys:
                        notice_msg = t("settings.saved_restart_required", keys=", ".join(restart_keys))
                    elif reloaded:
                        notice_msg = t("settings.saved_hot_reload", modules=", ".join(reloaded))
            except Exception:
                used_gateway = False

        if not used_gateway:
            try:
                update_env_file(self._env_path, overrides, create=True)
            except OSError as exc:
                try:
                    self.app.notify(
                        t("settings.save_failed", error=str(exc)),
                        severity="error",
                        timeout=6,
                    )
                except Exception:
                    pass
                return

        if self._env_path.is_file():
            try:
                load_dotenv(self._env_path, override=True)
            except Exception:
                pass
        set_locale(selected_locale)
        try:
            self.app.notify(notice_msg, timeout=6)
        except Exception:
            pass

        self.dismiss(True)
