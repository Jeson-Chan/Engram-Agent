"""Phase 3 Workstream D: SettingsScreen Section 6 (Independent Pi Config + One-Click Install) tests."""
from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any

from textual.app import App
from textual.containers import Container
from textual.widgets import Button, Input, Select, Static, Switch

from engram.backend.agents.multiagent.installer.pi_installer import (
    PiCliProbeResult,
    PiInstallResult,
)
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


async def _wait_until(pred: Any, timeout: float = 5.0) -> bool:
    import time

    deadline = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > deadline:
            return False
        await asyncio.sleep(0.02)
    return True


def _clear_pi_env(monkeypatch: Any) -> None:
    for key in (
        "ENGRAM_MULTIAGENT_SPECIALISTS",
        "ENGRAM_MULTIAGENT_PI_PROVIDER",
        "ENGRAM_MULTIAGENT_PI_API_KEY",
        "ENGRAM_MULTIAGENT_PI_BASE_URL",
        "ENGRAM_MULTIAGENT_PI_MODEL",
        "ENGRAM_MULTIAGENT_PI_THINKING",
    ):
        monkeypatch.delenv(key, raising=False)


def test_settings_pi_probe_uninstalled_then_one_click_install(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _clear_pi_env(monkeypatch)
    env_file = tmp_path / ".env"
    env_file.write_text("DEEPSEEK_API_KEY=sk-test\n", encoding="utf-8")

    installed_state = {"installed": False}

    def fake_probe() -> PiCliProbeResult:
        if installed_state["installed"]:
            return PiCliProbeResult(
                installed=True,
                executable="C:\\npm\\pi.cmd",
                version="1.5.2",
                npm_available=True,
                npm_path="C:\\npm\\npm.cmd",
            )
        return PiCliProbeResult(
            installed=False,
            executable=None,
            version=None,
            npm_available=True,
            npm_path="C:\\npm\\npm.cmd",
        )

    def fake_install() -> PiInstallResult:
        installed_state["installed"] = True
        return PiInstallResult(
            ok=True,
            executable="C:\\npm\\pi.cmd",
            version="1.5.2",
        )

    async def check() -> None:
        app = _Host(
            lambda: SettingsScreen(
                env_file,
                pi_probe_fn=fake_probe,
                pi_install_fn=fake_install,
            )
        )
        async with app.run_test(size=(110, 45)) as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, SettingsScreen)
            btn = screen.query_one("#pi-install-btn", Button)
            status = screen.query_one("#pi-cli-status", Static)

            assert await _wait_until(lambda: btn.display is True and btn.disabled is False)
            assert "npm" in str(status.render())

            # Trigger one-click install
            screen._start_pi_install()
            assert await _wait_until(lambda: btn.display is False and btn.disabled is True)
            assert "1.5.2" in str(status.render())
            assert any("1.5.2" in n for n in app.notifications)

    asyncio.run(check())


def test_settings_pi_probe_installed_hides_install_button(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _clear_pi_env(monkeypatch)
    env_file = tmp_path / ".env"
    env_file.write_text("DEEPSEEK_API_KEY=sk-test\n", encoding="utf-8")

    def fake_probe() -> PiCliProbeResult:
        return PiCliProbeResult(
            installed=True,
            executable="/usr/local/bin/pi",
            version="1.5.2",
            npm_available=True,
            npm_path="/usr/local/bin/npm",
        )

    async def check() -> None:
        app = _Host(lambda: SettingsScreen(env_file, pi_probe_fn=fake_probe))
        async with app.run_test(size=(110, 45)) as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, SettingsScreen)
            btn = screen.query_one("#pi-install-btn", Button)
            status = screen.query_one("#pi-cli-status", Static)
            assert await _wait_until(lambda: btn.display is False and btn.disabled is True)
            assert "1.5.2" in str(status.render())

    asyncio.run(check())


def test_settings_pi_probe_no_npm_disables_install_button(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _clear_pi_env(monkeypatch)
    env_file = tmp_path / ".env"

    def fake_probe() -> PiCliProbeResult:
        return PiCliProbeResult(
            installed=False,
            executable=None,
            version=None,
            npm_available=False,
            npm_path=None,
        )

    async def check() -> None:
        app = _Host(lambda: SettingsScreen(env_file, pi_probe_fn=fake_probe))
        async with app.run_test(size=(110, 45)) as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, SettingsScreen)
            btn = screen.query_one("#pi-install-btn", Button)
            status = screen.query_one("#pi-cli-status", Static)
            assert await _wait_until(lambda: "npm" in str(status.render()) and btn.disabled is True)
            assert btn.display is True

    asyncio.run(check())


def test_settings_pi_independent_config_and_toggle_saves_preserving_specialists(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _clear_pi_env(monkeypatch)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "DEEPSEEK_API_KEY=sk-ds\n"
        "ENGRAM_MULTIAGENT_SPECIALISTS=subagent,codex\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-ds")
    monkeypatch.setenv("ENGRAM_MULTIAGENT_SPECIALISTS", "subagent,codex")

    def fake_probe() -> PiCliProbeResult:
        return PiCliProbeResult(
            installed=True,
            executable="pi",
            version="1.5.2",
            npm_available=True,
            npm_path="npm",
        )

    async def check_enable_and_save() -> None:
        app = _Host(lambda: SettingsScreen(env_file, pi_probe_fn=fake_probe))
        async with app.run_test(size=(110, 45)) as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, SettingsScreen)

            pi_sw = screen.query_one("#toggle-pi-enabled", Switch)
            assert pi_sw.value is False  # codex only, pi not present

            pi_sw.value = True
            screen.query_one("#pi-provider-select", Select).value = "custom"
            screen.query_one("#input-ENGRAM_MULTIAGENT_PI_API_KEY", Input).value = "sk-pi-only"
            screen.query_one("#input-ENGRAM_MULTIAGENT_PI_BASE_URL", Input).value = "https://pi.relay/v1"
            screen.query_one("#input-ENGRAM_MULTIAGENT_PI_MODEL", Input).value = "qwen3-coder"
            screen.query_one("#pi-thinking-select", Select).value = "high"

            screen._do_save()
            await pilot.pause()
            assert app.dismissed == [True]

    asyncio.run(check_enable_and_save())
    saved = env_file.read_text(encoding="utf-8")
    assert "ENGRAM_MULTIAGENT_SPECIALISTS=subagent,codex,pi" in saved
    assert "ENGRAM_MULTIAGENT_PI_PROVIDER=custom" in saved
    assert "ENGRAM_MULTIAGENT_PI_API_KEY=sk-pi-only" in saved
    assert "ENGRAM_MULTIAGENT_PI_BASE_URL=https://pi.relay/v1" in saved
    assert "ENGRAM_MULTIAGENT_PI_MODEL=qwen3-coder" in saved
    assert "ENGRAM_MULTIAGENT_PI_THINKING=high" in saved

    # Now re-open and disable pi -> preserves subagent,codex
    async def check_disable_and_preserve() -> None:
        app = _Host(lambda: SettingsScreen(env_file, pi_probe_fn=fake_probe))
        async with app.run_test(size=(110, 45)) as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, SettingsScreen)
            pi_sw = screen.query_one("#toggle-pi-enabled", Switch)
            assert pi_sw.value is True
            pi_sw.value = False
            screen._do_save()
            await pilot.pause()

    asyncio.run(check_disable_and_preserve())
    saved2 = env_file.read_text(encoding="utf-8")
    assert "ENGRAM_MULTIAGENT_SPECIALISTS=subagent,codex" in saved2


def test_settings_pi_install_progress_animation_and_dismiss_safety(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _clear_pi_env(monkeypatch)
    env_file = tmp_path / ".env"

    def fake_probe() -> PiCliProbeResult:
        return PiCliProbeResult(
            installed=False,
            executable=None,
            version=None,
            npm_available=True,
            npm_path="npm",
        )

    # 1. Slow install -> INSTALLING displayed while running, DONE + timer stopped on success
    gate_ok = threading.Event()
    started_ok = threading.Event()

    def slow_install_ok() -> PiInstallResult:
        started_ok.set()
        gate_ok.wait(timeout=5.0)
        return PiInstallResult(ok=True, executable="pi", version="1.6.0")

    async def check_success() -> None:
        app = _Host(
            lambda: SettingsScreen(
                env_file,
                pi_probe_fn=fake_probe,
                pi_install_fn=slow_install_ok,
            )
        )
        async with app.run_test(size=(110, 45)) as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, SettingsScreen)
            btn = screen.query_one("#pi-install-btn", Button)
            progress = screen.query_one("#pi-install-progress", Static)
            assert await _wait_until(lambda: btn.display is True and btn.disabled is False)
            assert progress.display is False

            screen._start_pi_install()
            assert await _wait_until(lambda: started_ok.is_set())
            await pilot.pause(0.22)
            assert progress.display is True
            assert "INSTALLING" in str(progress.render())
            assert screen._pi_anim_timer is not None

            gate_ok.set()
            assert await _wait_until(lambda: screen._pi_anim_timer is None)
            await pilot.pause()
            assert progress.display is True
            assert "DONE" in str(progress.render())

    asyncio.run(check_success())

    # 2. Failure -> hides progress and stops timer
    gate_fail = threading.Event()
    started_fail = threading.Event()

    def slow_install_fail() -> PiInstallResult:
        started_fail.set()
        gate_fail.wait(timeout=5.0)
        return PiInstallResult(ok=False, executable=None, version=None, error="npm failed")

    async def check_failure() -> None:
        app = _Host(
            lambda: SettingsScreen(
                env_file,
                pi_probe_fn=fake_probe,
                pi_install_fn=slow_install_fail,
            )
        )
        async with app.run_test(size=(110, 45)) as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, SettingsScreen)
            btn = screen.query_one("#pi-install-btn", Button)
            progress = screen.query_one("#pi-install-progress", Static)
            assert await _wait_until(lambda: btn.display is True and btn.disabled is False)

            screen._start_pi_install()
            assert await _wait_until(lambda: started_fail.is_set())
            assert progress.display is True

            gate_fail.set()
            assert await _wait_until(lambda: screen._pi_anim_timer is None and progress.display is False)

    asyncio.run(check_failure())

    # 3. Dismissing mid-install raises no exception and stops timer
    gate_dismiss = threading.Event()
    started_dismiss = threading.Event()

    def slow_install_dismiss() -> PiInstallResult:
        started_dismiss.set()
        gate_dismiss.wait(timeout=5.0)
        return PiInstallResult(ok=True, executable="pi", version="1.6.0")

    async def check_dismiss() -> None:
        app = _Host(
            lambda: SettingsScreen(
                env_file,
                pi_probe_fn=fake_probe,
                pi_install_fn=slow_install_dismiss,
            )
        )
        async with app.run_test(size=(110, 45)) as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, SettingsScreen)
            btn = screen.query_one("#pi-install-btn", Button)
            assert await _wait_until(lambda: btn.display is True and btn.disabled is False)

            screen._start_pi_install()
            assert await _wait_until(lambda: started_dismiss.is_set())
            assert screen._pi_anim_timer is not None

            screen.action_dismiss_panel()
            await pilot.pause()
            assert app.dismissed == [False]
            assert screen._pi_anim_timer is None
            gate_dismiss.set()
            await pilot.pause()

    asyncio.run(check_dismiss())


def test_settings_strict_diff_save_command_lists_and_gateway_put_config(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Strict diff prevents container env leakage; sandbox allow/block lists, validation & PUT /config work."""
    from dotenv import dotenv_values

    _clear_pi_env(monkeypatch)
    # Simulate Docker container env vars present in process environment
    monkeypatch.setenv("ENGRAM_REDIS_URL", "redis://redis:6379/0")
    monkeypatch.setenv("ENGRAM_MEMORY_PG_DSN", "postgresql://engram:engram@postgres:5432/engram")
    monkeypatch.delenv("ENGRAM_SANDBOX_ALLOWED_COMMANDS", raising=False)
    monkeypatch.delenv("ENGRAM_SANDBOX_BLOCKED_COMMANDS", raising=False)
    monkeypatch.delenv("ENGRAM_MEMORY_PHASE2_TURNS", raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text("DEEPSEEK_API_KEY=sk-from-file\n", encoding="utf-8")

    # Even if stale DEEPSEEK_API_KEY is in os.environ, .env file value takes precedence on load
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-stale-env")

    gw_calls: list[dict[str, str]] = []

    class _FakeGateway:
        def status(self) -> dict[str, Any]:
            return {
                "multiagent": {
                    "specialists": ["subagent", "pi"],
                    "pi_status": {
                        "installed": True,
                        "executable": "/usr/bin/pi",
                        "version": "1.10.0",
                        "npm_available": True,
                    },
                }
            }

        def update_config(self, updates: dict[str, str]) -> dict[str, Any]:
            gw_calls.append(dict(updates))
            from engram.backend.app.cli.setup_wizard import update_env_file

            update_env_file(env_file, updates, create=True)
            return {
                "ok": True,
                "saved_keys": sorted(updates.keys()),
                "reloaded": ["sandbox", "multiagent"],
                "restart_required": False,
                "restart_required_keys": [],
            }

    class _HostWithGw(_Host):
        def __init__(self, factory: Any) -> None:
            super().__init__(factory)
            self._gateway = _FakeGateway()
            self._is_remote_gateway = False

    async def check() -> None:
        app = _HostWithGw(lambda: SettingsScreen(env_file))
        async with app.run_test(size=(110, 45)) as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, SettingsScreen)

            # Gateway probe used _gateway cleanly
            status = screen.query_one("#pi-cli-status", Static)
            assert await _wait_until(lambda: "1.10.0" in str(status.render()))

            # .env file won over stale os.environ
            assert screen._initial_values["DEEPSEEK_API_KEY"] == "sk-from-file"

            # Invalid int rejected before dismissing
            turns_input = screen.query_one("#input-ENGRAM_MEMORY_PHASE2_TURNS", Input)
            turns_input.value = "not-a-number"
            screen._do_save()
            await pilot.pause()
            assert app.dismissed == []
            assert any("ENGRAM_MEMORY_PHASE2_TURNS" in n for n in app.notifications)

            # Reset invalid field; edit sandbox command allow/block lists only
            turns_input.value = ""
            screen.query_one("#input-ENGRAM_SANDBOX_ALLOWED_COMMANDS", Input).value = "docker,kubectl"
            screen.query_one("#input-ENGRAM_SANDBOX_BLOCKED_COMMANDS", Input).value = "rm,wget"
            screen._do_save()
            await pilot.pause()

        assert app.dismissed == [True]
        assert len(gw_calls) == 1
        assert gw_calls[0] == {
            "ENGRAM_SANDBOX_ALLOWED_COMMANDS": "docker,kubectl",
            "ENGRAM_SANDBOX_BLOCKED_COMMANDS": "rm,wget",
        }
        saved = dotenv_values(env_file)
        assert saved["ENGRAM_SANDBOX_ALLOWED_COMMANDS"] == "docker,kubectl"
        assert saved["ENGRAM_SANDBOX_BLOCKED_COMMANDS"] == "rm,wget"
        # Container env vars were NOT written into host .env
        assert "ENGRAM_REDIS_URL" not in saved
        assert "ENGRAM_MEMORY_PG_DSN" not in saved

    asyncio.run(check())
