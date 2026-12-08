"""SettingsScreen — Ctrl+B 配置面板（Textual ModalScreen）。

支持切换并编辑任意非 fake LLM Provider（切换时保留内存草稿不丢）、
Tavily 搜索、Skill / MCP / 沙箱模式，以及长期记忆与冷热分层配置。
保存时直写 .env 文件 + load_dotenv reload，变更下轮或重启 Gateway 生效。
"""
from __future__ import annotations

import os
from pathlib import Path

from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Select, Static, Switch

from engram.backend.agents.config.provider_profile import ProviderProfile
from engram.backend.app.i18n import get_locale, set_locale, t
from engram.backend.app.tui import theme
from engram.backend.app.tui.env_schema import (
    DEFAULT_MULTIAGENT_MAX_CONCURRENT,
    DEFAULT_MULTIAGENT_TOOL_GROUPS,
    DEFAULT_PG_DSN,
    DEFAULT_PHASE2_TURNS,
    DEFAULT_REDIS_URL,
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

    def __init__(self, env_path: Path) -> None:
        super().__init__()
        self._env_path = env_path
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
            if key in os.environ:
                return (os.environ.get(key) or "").strip()
            return (env_file_vals.get(key) or "").strip()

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
            ]
        )

        self._initial_values: dict[str, str] = {
            k: _read_env(k) for k in self._tracked_string_keys
        }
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
        self._locale_select: Select[str] | None = None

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

            yield Static(t("settings.scope_note"), id="settings-scope-note")
            with Container(id="settings-actions"):
                yield Button(t("settings.save_btn"), id="save-btn", variant="primary")

    def on_mount(self) -> None:
        """挂载即聚焦第一个可编辑 Input，保证打开即键盘可达。"""
        if self._key_input is not None:
            self._key_input.focus()
            return
        for field_widget in self._fields.values():
            field_widget.focus()
            return
        for toggle_widget in self._toggles.values():
            toggle_widget.focus()
            return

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

    def _do_save(self) -> None:
        """收集全部草稿与开关值 → 仅写入变更或原非空项 → load_dotenv reload → 关闭面板。"""
        from dotenv import load_dotenv
        from engram.backend.app.cli.setup_wizard import update_env_file

        self._flush_active_provider_draft()
        for env_key, widget in self._fields.items():
            self._drafts[env_key] = widget.value.strip()

        overrides: dict[str, str] = {}
        for env_key in self._tracked_string_keys:
            cur = self._drafts.get(env_key, "").strip()
            init = self._initial_values.get(env_key, "").strip()
            if cur != init or bool(init):
                overrides[env_key] = cur

        for env_key in (
            "ENGRAM_SKILL_ENABLED",
            "ENGRAM_MCP_ENABLED",
            "ENGRAM_MEMORY_PHASE2_ENABLED",
            "ENGRAM_MULTIAGENT_ENABLED",
        ):
            sw = self._toggles.get(env_key)
            if sw is not None:
                overrides[env_key] = "true" if sw.value else "false"

        mem_sw = self._toggles.get("ENGRAM_MEMORY_USE")
        if mem_sw is not None:
            mem_cur = "default" if mem_sw.value else ""
            mem_init = self._initial_values.get("ENGRAM_MEMORY_USE", "")
            if mem_cur != mem_init or bool(mem_init):
                overrides["ENGRAM_MEMORY_USE"] = mem_cur

        if self._sandbox_select is not None:
            sb_val = self._sandbox_select.value
            sb_cur = "" if sb_val is Select.BLANK else str(sb_val).strip()
            sb_init = self._initial_values.get("ENGRAM_SANDBOX_USE", "")
            if sb_cur != sb_init or bool(sb_init):
                overrides["ENGRAM_SANDBOX_USE"] = sb_cur

        selected_locale = get_locale()
        if self._locale_select is not None:
            loc_val = self._locale_select.value
            if loc_val is not Select.BLANK and isinstance(loc_val, str):
                selected_locale = set_locale(loc_val)
                overrides["ENGRAM_LOCALE"] = selected_locale

        update_env_file(self._env_path, overrides, create=True)
        load_dotenv(self._env_path, override=True)
        set_locale(selected_locale)
        try:
            self.app.notify(
                t("settings.saved_notice"),
                timeout=6,
            )
        except Exception:
            pass

        self.dismiss(True)
