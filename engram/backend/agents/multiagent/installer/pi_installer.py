"""PiInstaller — 后台/同步安装与探测 pi coding agent（决策 2：不阻塞主流程 + TUI 提示）。

设计（spec.md PiInstaller Requirement + design_docs/46 §10.4）:
- pi 装到与 Engram 相同环境（沙箱镜像或 WSL2），保证 PATH 可见
- Windows `.cmd` 优先解析，避免命中 `.ps1` 触发 `[WinError 193]`
- daemon thread 后台 npm install -g @earendil-works/pi-coding-agent --ignore-scripts
- 也提供同步 install_sync() 与 probe_pi_cli() 供 `/pi install` 与 SettingsScreen 一键安装
- 装完写 flag file（~/.engram/pi-installed.flag），下次启动 pi specialist 自动可用
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def resolve_executable(
    name: str,
    which_fn: Callable[[str], str | None] | None = None,
) -> str | None:
    """Resolve an executable path, preferring ``.cmd`` / ``.bat`` over ``.ps1`` on Windows."""
    resolver = which_fn or shutil.which
    if os.name == "nt" and not name.lower().endswith((".cmd", ".bat", ".exe", ".ps1")):
        candidates: tuple[str, ...] = (f"{name}.cmd", f"{name}.bat", name)
    else:
        candidates = (name,)
    for candidate in candidates:
        resolved = resolver(candidate)
        if resolved:
            return resolved
    return None


def _wrap_script_command(executable: str, *args: str) -> list[str]:
    """Wrap ``.ps1`` scripts via PowerShell; run binaries/``.cmd`` directly."""
    if executable.lower().endswith(".ps1"):
        return [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            executable,
            *args,
        ]
    return [executable, *args]


@dataclass(frozen=True)
class PiCliProbeResult:
    """Local Pi CLI and npm availability probe result."""

    installed: bool
    executable: str | None
    version: str | None
    npm_available: bool
    npm_path: str | None


@dataclass(frozen=True)
class PiInstallResult:
    """Result of synchronous Pi CLI installation via npm."""

    ok: bool
    executable: str | None
    version: str | None
    error: str = ""


class PiInstaller:
    """安装与探测 Pi coding agent（后台非阻塞 + 同步一键安装，决策 2）。

    pi 装到与 Engram 相同环境（沙箱镜像或 WSL2），保证 PATH 可见。
    """

    PACKAGE_NAME = "@earendil-works/pi-coding-agent"
    FLAG_FILE = Path.home() / ".engram" / "pi-installed.flag"

    def __init__(self, auto_install: bool = True) -> None:
        self._auto_install = auto_install
        self._install_status = "not_started"  # not_started / installing / done / failed
        self._install_thread: threading.Thread | None = None

    def ensure_installed(self) -> bool:
        """检测 pi 是否已装；未装时启动后台安装（非阻塞）。

        返回：
        - True：pi 已装，立即可用
        - False：pi 不可用（未装 + auto_install=false，或 npm 不可用，或后台安装中）
        """
        if self._is_installed():
            return True

        if not self._auto_install:
            logger.warning(
                "[PiSpecialist] pi CLI not installed and auto_install=false. "
                "Install manually: npm install -g @earendil-works/pi-coding-agent"
            )
            return False

        if not self._is_npm_available():
            logger.warning(
                "[PiSpecialist] npm not available, cannot auto-install pi. "
                "Install Node.js first: https://nodejs.org/"
            )
            return False

        # 后台安装（不阻塞）
        self._install_status = "installing"
        self._install_thread = threading.Thread(
            target=self._install_in_background,
            daemon=True,
            name="pi-installer",
        )
        self._install_thread.start()
        logger.info(
            "[PiSpecialist] pi CLI not installed. "
            "Background install started (npm install -g %s). "
            "Pi specialist will be available after restart.",
            self.PACKAGE_NAME,
        )
        return False

    @property
    def status(self) -> str:
        """供 TUI 显示安装状态（决策 2）。

        返：
        - "not_started"：未启动安装
        - "installing"：后台安装中
        - "done"：安装完成（重启后可用）
        - "failed"：安装失败
        """
        return self._install_status

    def probe_pi_cli(self) -> PiCliProbeResult:
        """Probe local ``pi`` CLI and ``npm`` availability + trimmed version."""
        pi_exe = resolve_executable("pi", shutil.which)
        npm_exe = resolve_executable("npm", shutil.which)
        version: str | None = None
        if pi_exe:
            try:
                proc = subprocess.run(
                    _wrap_script_command(pi_exe, "--version"),
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if proc.returncode == 0:
                    raw = (proc.stdout or "").strip()
                    if raw:
                        version = raw.splitlines()[0].strip()
            except Exception:
                version = None
        return PiCliProbeResult(
            installed=pi_exe is not None,
            executable=pi_exe,
            version=version,
            npm_available=npm_exe is not None,
            npm_path=npm_exe,
        )

    def _run_npm_install(self, timeout: int = 300) -> tuple[bool, str]:
        """Run global npm install for Pi CLI and update ``_install_status`` / ``FLAG_FILE``."""
        npm_path = resolve_executable("npm", shutil.which)
        if not npm_path:
            self._install_status = "failed"
            logger.error("[PiSpecialist] npm not found in PATH")
            return False, "npm not found in PATH"

        self._install_status = "installing"
        try:
            result = subprocess.run(
                _wrap_script_command(
                    npm_path,
                    "install",
                    "-g",
                    "--ignore-scripts",
                    self.PACKAGE_NAME,
                ),
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            if result.returncode == 0:
                self.FLAG_FILE.parent.mkdir(parents=True, exist_ok=True)
                self.FLAG_FILE.touch()
                self._install_status = "done"
                logger.info(
                    "[PiSpecialist] pi CLI installed successfully. "
                    "Restart Engram to enable pi specialist."
                )
                return True, ""

            self._install_status = "failed"
            err_detail = (result.stderr or result.stdout or "").strip()[:500]
            err_msg = f"npm install failed (exit {result.returncode}): {err_detail}".strip()
            logger.error("[PiSpecialist] %s", err_msg)
            return False, err_msg
        except subprocess.TimeoutExpired:
            self._install_status = "failed"
            err_msg = f"pi install timed out ({timeout}s)"
            logger.error("[PiSpecialist] %s", err_msg)
            return False, err_msg
        except Exception as exc:
            self._install_status = "failed"
            err_msg = f"pi install crashed: {exc}"
            logger.error("[PiSpecialist] %s", err_msg)
            return False, err_msg

    def install_sync(self, timeout: int = 300) -> PiInstallResult:
        """Synchronously install Pi CLI globally via npm (for ``/pi install`` & SettingsScreen)."""
        ok, err_msg = self._run_npm_install(timeout=timeout)
        if not ok:
            return PiInstallResult(
                ok=False,
                executable=None,
                version=None,
                error=err_msg,
            )
        probe = self.probe_pi_cli()
        return PiInstallResult(
            ok=True,
            executable=probe.executable,
            version=probe.version,
        )

    def get_diagnostics(self, cred_provider: Any | None = None) -> dict[str, Any]:
        """Return authoritative Pi CLI + credential diagnostics for Gateway /status."""
        probe = self.probe_pi_cli()
        cred_ok = False
        if cred_provider is not None:
            try:
                cred_ok = cred_provider.get_credential() is not None
            except Exception:
                cred_ok = False
        reason = ""
        if not probe.installed:
            reason = "pi_cli_not_installed"
        elif cred_provider is not None and not cred_ok:
            reason = "pi_credential_missing"
        in_docker = Path("/.dockerenv").exists() or os.environ.get("ENGRAM_DOCKER", "").strip() == "1"
        return {
            "installed": probe.installed,
            "executable": probe.executable,
            "version": probe.version,
            "npm_available": probe.npm_available,
            "npm_path": probe.npm_path,
            "credential_ok": cred_ok,
            "in_docker": in_docker,
            "reason": reason,
        }

    def _is_installed(self) -> bool:
        """检测 pi 是否已装（必须真实可执行，避免过期 flag file 误判）。"""
        return resolve_executable("pi", shutil.which) is not None

    def _is_npm_available(self) -> bool:
        """检测 npm 是否可用（pi 是 npm 包）。"""
        return resolve_executable("npm", shutil.which) is not None

    def _install_in_background(self) -> None:
        """后台 npm install（daemon thread，不阻塞）。"""
        self._run_npm_install(timeout=300)
