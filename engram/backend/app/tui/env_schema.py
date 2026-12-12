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

LOCAL_SANDBOX_PROFILE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("开发模式 (dev — 本机路径直写，拦截敏感目录)", "dev"),
    ("容器模式 (container — 仅限挂载目录)", "container"),
)
DEFAULT_WORKSPACE_MOUNT_TARGET = "/mnt/engram/project"

DEFAULT_PHASE2_TURNS = "3"
DEFAULT_REDIS_URL = "redis://localhost:6379/0"
DEFAULT_PG_DSN = "postgresql://engram:engram@localhost:5432/engram"
DEFAULT_MULTIAGENT_MAX_CONCURRENT = "3"
DEFAULT_MULTIAGENT_TOOL_GROUPS = "core"

PI_PROVIDER_OPTIONS: tuple[tuple[str, str], ...] = (
    ("自动复用主模型 (auto)", ""),
    ("deepseek", "deepseek"),
    ("openai", "openai"),
    ("anthropic", "anthropic"),
    ("google", "google"),
    ("kimi-coding", "kimi-coding"),
    ("minimax", "minimax"),
    ("openrouter", "openrouter"),
    ("custom", "custom"),
)

PI_THINKING_OPTIONS: tuple[tuple[str, str], ...] = (
    ("off", "off"),
    ("low", "low"),
    ("medium", "medium"),
    ("high", "high"),
)


def editable_provider_profiles() -> list[ProviderProfile]:
    """Return all user-editable (non-fake) LLM provider profiles."""
    return [profile for profile in PROVIDER_PROFILES if profile.name != "fake"]


def is_docker_env() -> bool:
    """Detect whether the current process is running inside a Docker environment."""
    return Path("/.dockerenv").exists() or os.environ.get("ENGRAM_DOCKER", "").strip() == "1"
