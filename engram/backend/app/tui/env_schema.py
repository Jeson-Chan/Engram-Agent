"""Shared environment schema and constants for TUI SettingsScreen & GuideScreen."""

from __future__ import annotations

import os
from pathlib import Path

from engram.backend.agents.config.provider_profile import PROVIDER_PROFILES, ProviderProfile

LOCAL_SANDBOX = (
    "engram.backend.agents.sandbox.local.local_sandbox_provider:LocalSandboxProvider"
)
DOCKER_SANDBOX = (
    "engram.backend.agents.sandbox.docker.docker_sandbox_provider:DockerSandboxProvider"
)

SANDBOX_OPTIONS: tuple[tuple[str, str], ...] = (
    ("关闭（off）", ""),
    ("Local 宿主机沙箱", LOCAL_SANDBOX),
    ("Docker 隔离沙箱", DOCKER_SANDBOX),
)

DEFAULT_PHASE2_TURNS = "3"
DEFAULT_REDIS_URL = "redis://localhost:6379/0"
DEFAULT_PG_DSN = "postgresql://engram:engram@localhost:5432/engram"
DEFAULT_MULTIAGENT_MAX_CONCURRENT = "3"
DEFAULT_MULTIAGENT_TOOL_GROUPS = "core"


def editable_provider_profiles() -> list[ProviderProfile]:
    """Return all user-editable (non-fake) LLM provider profiles."""
    return [profile for profile in PROVIDER_PROFILES if profile.name != "fake"]


def is_docker_env() -> bool:
    """Detect whether the current process is running inside a Docker environment."""
    return Path("/.dockerenv").exists() or os.environ.get("ENGRAM_DOCKER", "").strip() == "1"
