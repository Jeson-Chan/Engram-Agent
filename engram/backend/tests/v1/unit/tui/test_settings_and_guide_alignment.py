"""Batch B1 回归：env_schema、可编辑 SettingsScreen 与 /guide 向导对齐。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from textual.app import App
from textual.containers import Container
from textual.widgets import Input, Select, Switch

from engram.backend.app.tui.app import EngramTUI
from engram.backend.app.tui.cockpit import GatewayClient
from engram.backend.app.tui.env_schema import (
    DEFAULT_PG_DSN,
    DEFAULT_PHASE2_TURNS,
    DEFAULT_REDIS_URL,
    DOCKER_SANDBOX,
    LOCAL_SANDBOX,
    SANDBOX_OPTIONS,
    editable_provider_profiles,
    is_docker_env,
)
from engram.backend.app.tui.guide_screen import GuideScreen
from engram.backend.app.tui.settings_screen import SettingsScreen


class _Host(App):
    def __init__(self, factory: Any) -> None:
        super().__init__()
        self._factory = factory
        self.dismissed: list[Any] = []
        self.notifications: list[str] = []

    def compose(self):
        yield Container()

    def on_mount(self) -> None:
        self.push_screen(self._factory(), callback=self.dismissed.append)

    def notify(self, message: str, *args: Any, **kwargs: Any) -> None:
        self.notifications.append(str(message))
        super().notify(message, *args, **kwargs)


def _probes(*, docker_ok: bool = False, redis_ok: bool = True, pg_ok: bool = True) -> dict[str, Any]:
    def res(name: str, ok: bool, detail: str = "") -> SimpleNamespace:
        return SimpleNamespace(available=ok, detail=detail or f"{name} ok")

    return {
        "tavily": res("tavily", False, "未配置"),
        "mcp_config": res("mcp", False, "缺少 .engram/mcp_servers.yaml"),
        "docker": res("docker", docker_ok, "Docker 29.0"),
        "deployment": res("deployment", False, "宿主机直跑（venv）"),
        "redis": res("redis", redis_ok, "Redis 可达"),
        "pg": res("pg", pg_ok, "Postgres 可达"),
    }


def test_env_schema_constants_and_profiles(monkeypatch: Any) -> None:
    assert LOCAL_SANDBOX.endswith(":LocalSandboxProvider")
    assert DOCKER_SANDBOX.endswith(":DockerSandboxProvider")
    assert [v for _, v in SANDBOX_OPTIONS] == ["", LOCAL_SANDBOX, DOCKER_SANDBOX]
    assert DEFAULT_PHASE2_TURNS == "3"
    assert DEFAULT_REDIS_URL.startswith("redis://")
    assert DEFAULT_PG_DSN.startswith("postgresql://")

    names = [p.name for p in editable_provider_profiles()]
    assert "fake" not in names
    assert "deepseek" in names and "openai" in names and "custom" in names

    monkeypatch.setenv("ENGRAM_DOCKER", "1")
    assert is_docker_env() is True


def test_settings_provider_switch_preserves_drafts_and_saves_cleanly(
    tmp_path: Path, monkeypatch: Any
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "DEEPSEEK_API_KEY=sk-ds-old\n"
        "OPENAI_API_KEY=sk-oai-old\n"
        "ENGRAM_MEMORY_USE=default\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-ds-old")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-oai-old")
    monkeypatch.setenv("ENGRAM_MEMORY_USE", "default")
    for k in (
        "DEEPSEEK_BASE_URL",
        "DEEPSEEK_MODEL",
        "OPENAI_BASE_URL",
        "OPENAI_MODEL",
        "TAVILY_API_KEY",
        "ENGRAM_SANDBOX_USE",
        "ENGRAM_REDIS_URL",
        "ENGRAM_MEMORY_PG_DSN",
        "ENGRAM_MEMORY_PHASE2_TURNS",
        "ENGRAM_SKILL_ENABLED",
        "ENGRAM_MCP_ENABLED",
        "ENGRAM_MEMORY_PHASE2_ENABLED",
    ):
        monkeypatch.delenv(k, raising=False)

    async def check() -> None:
        app = _Host(lambda: SettingsScreen(env_file))
        async with app.run_test(size=(110, 40)) as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, SettingsScreen)

            # Provider Select 包含全部非 fake provider，默认选中已配置的 deepseek
            psel = screen.query_one("#provider-select", Select)
            assert psel.value == "deepseek"
            key_inp = screen.query_one("#provider-api-key", Input)
            assert key_inp.value == "sk-ds-old"

            # 清空 DEEPSEEK_API_KEY（从非空清空应写 ""）
            key_inp.value = ""

            # 切到 openai：草稿保留，加载 openai 已有 key 并编辑 model
            psel.value = "openai"
            await pilot.pause()
            assert key_inp.value == "sk-oai-old"
            model_inp = screen.query_one("#provider-model", Input)
            model_inp.value = "gpt-4.1"

            # 切回 deepseek：刚才清空的草稿不丢失
            psel.value = "deepseek"
            await pilot.pause()
            assert key_inp.value == ""

            # 再切到 custom 并填写，验证多 provider 草稿同时保存
            psel.value = "custom"
            await pilot.pause()
            key_inp.value = "sk-custom"
            screen.query_one("#provider-base-url", Input).value = "https://relay.example.com/v1"
            model_inp.value = "custom-v1"

            # 沙箱选 Docker；关闭长期记忆；开启 Skill 与 Phase2 并改轮数
            screen.query_one("#sandbox-select", Select).value = DOCKER_SANDBOX
            screen.query_one("#toggle-ENGRAM_MEMORY_USE", Switch).value = False
            screen.query_one("#toggle-ENGRAM_SKILL_ENABLED", Switch).value = True
            screen.query_one("#toggle-ENGRAM_MEMORY_PHASE2_ENABLED", Switch).value = True
            screen.query_one("#input-ENGRAM_MEMORY_PHASE2_TURNS", Input).value = "6"

            screen._do_save()
            await pilot.pause()
            assert app.dismissed == [True]

    asyncio.run(check())
    saved = env_file.read_text(encoding="utf-8")
    assert "DEEPSEEK_API_KEY=\n" in saved
    assert "OPENAI_MODEL=gpt-4.1" in saved
    assert "CUSTOM_API_KEY=sk-custom" in saved
    assert "CUSTOM_BASE_URL=https://relay.example.com/v1" in saved
    assert "CUSTOM_MODEL=custom-v1" in saved
    assert f"ENGRAM_SANDBOX_USE={DOCKER_SANDBOX}" in saved
    assert "ENGRAM_MEMORY_USE=\n" in saved
    assert "ENGRAM_SKILL_ENABLED=true" in saved
    assert "ENGRAM_MEMORY_PHASE2_ENABLED=true" in saved
    assert "ENGRAM_MEMORY_PHASE2_TURNS=6" in saved
    # 未触碰的可选空字段不污染 .env
    assert "TAVILY_API_KEY" not in saved
    assert "ENGRAM_REDIS_URL" not in saved
    assert "ENGRAM_MEMORY_PG_DSN" not in saved


def test_settings_handles_custom_sandbox_and_docker_notice(
    tmp_path: Path, monkeypatch: Any
) -> None:
    env_file = tmp_path / "new.env"
    monkeypatch.setenv("ENGRAM_SANDBOX_USE", "custom.mod:CustomSandbox")
    monkeypatch.setenv("ENGRAM_DOCKER", "1")

    async def check() -> None:
        app = _Host(lambda: SettingsScreen(env_file))
        async with app.run_test(size=(110, 40)) as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, SettingsScreen)
            sb = screen.query_one("#sandbox-select", Select)
            assert sb.value == "custom.mod:CustomSandbox"
            notes = list(screen.query(".docker-note"))
            assert notes
            # 首次保存应自动创建不存在的 .env
            screen._do_save()
            await pilot.pause()
            assert app.dismissed == [True]

    asyncio.run(check())
    assert env_file.exists()
    assert "ENGRAM_SANDBOX_USE=custom.mod:CustomSandbox" in env_file.read_text(encoding="utf-8")


def test_ctrl_b_opens_settings_even_when_env_missing(tmp_path: Path, monkeypatch: Any) -> None:
    tui = EngramTUI(gateway_client=GatewayClient(base_url="http://127.0.0.1:1"))

    async def check() -> None:
        async with tui.run_test(size=(110, 35)) as pilot:
            await pilot.pause()
            # 即便项目根 .env 不存在，Ctrl+B 也应正常打开 SettingsScreen（不提前拦截）
            monkeypatch.setattr(Path, "exists", lambda self: False)
            tui.action_toggle_settings()
            await pilot.pause()
            assert isinstance(tui.screen, SettingsScreen)
            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(tui.screen, SettingsScreen)

    asyncio.run(check())


def test_guide_sandbox_cycles_docker_and_phase2_turns_and_dual_inputs(
    tmp_path: Path, monkeypatch: Any
) -> None:
    env_file = tmp_path / ".env"
    for key in (
        "TAVILY_API_KEY",
        "ENGRAM_SKILL_ENABLED",
        "ENGRAM_MCP_ENABLED",
        "ENGRAM_SANDBOX_USE",
        "ENGRAM_REDIS_URL",
        "ENGRAM_MEMORY_PG_DSN",
        "ENGRAM_MEMORY_USE",
        "ENGRAM_MEMORY_PHASE2_ENABLED",
        "ENGRAM_MEMORY_PHASE2_TURNS",
    ):
        monkeypatch.delenv(key, raising=False)

    async def check() -> None:
        app = _Host(lambda: GuideScreen(env_file, probes=_probes(docker_ok=True)))
        async with app.run_test(size=(100, 34)) as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, GuideScreen)

            # 1) Sandbox 步：Enter 两次切到 Docker（跳过 -> Local -> Docker）
            screen.step_index = 3
            screen._refresh_ui()
            await pilot.press("enter")
            await pilot.pause()
            assert screen._effective_sandbox_value() == LOCAL_SANDBOX
            await pilot.press("enter")
            await pilot.pause()
            assert screen._effective_sandbox_value() == DOCKER_SANDBOX

            # 2) memory_tier 步：开启后 #guide-input 与 #guide-input-1 同时可见，Tab 可切焦点
            screen.step_index = 4
            screen._refresh_ui()
            await pilot.press("enter")
            await pilot.pause()
            in0 = screen.query_one("#guide-input", Input)
            in1 = screen.query_one("#guide-input-1", Input)
            assert in0.display is True and in1.display is True
            assert in0.has_focus
            await pilot.press("tab")
            await pilot.pause()
            assert in1.has_focus
            await pilot.press("shift+tab")
            await pilot.pause()
            assert in0.has_focus

            # 3) phase2 步：开启后显示 ENGRAM_MEMORY_PHASE2_TURNS（默认 3），支持修改
            screen.step_index = 6
            screen._refresh_ui()
            await pilot.press("enter")
            await pilot.pause()
            turns_in = screen.query_one("#guide-input", Input)
            assert turns_in.display is True
            assert turns_in.value == "3"
            turns_in.value = "5"
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()

            # 4) 汇总确认写入
            screen.step_index = screen._summary_index()
            screen._refresh_ui()
            await pilot.press("enter")
            await pilot.pause()
            assert app.dismissed == [True]

    asyncio.run(check())
    text = env_file.read_text(encoding="utf-8")
    assert f"ENGRAM_SANDBOX_USE={DOCKER_SANDBOX}" in text
    assert "ENGRAM_MEMORY_PHASE2_ENABLED=true" in text
    assert "ENGRAM_MEMORY_PHASE2_TURNS=5" in text
    assert "ENGRAM_MEMORY_USE=default" in text
