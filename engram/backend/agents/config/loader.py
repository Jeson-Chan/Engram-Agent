from __future__ import annotations

import os
import shutil
from copy import deepcopy
from pathlib import Path
from typing import Any

from engram.backend.agents.config.defaults import DEFAULT_CONFIG, EXPERT_PROFILE
from engram.backend.agents.config.schema import (
    AppConfig,
    ContextGovernanceConfig,
    MiddlewareConfig,
    ModelConfig,
    ObservabilityConfig,
    ReportingConfig,
    RuntimeConfig,
    ToolConfig,
)
from engram.backend.agents.memory.config import MemoryConfig
from engram.backend.agents.sandbox.integration.config import SandboxConfig


class ConfigError(ValueError):
    """Raised when config cannot be loaded or validated."""


def load_config(
    expert_mode: bool = False,
    cli_overrides: dict[str, Any] | None = None,
) -> AppConfig:
    overrides = cli_overrides or {}
    # expert_mode: cli_overrides 优先，其次参数，最后默认 False
    selected_expert = bool(overrides.get("expert_mode", expert_mode))

    raw = deepcopy(DEFAULT_CONFIG)
    if selected_expert:
        _deep_merge(raw, EXPERT_PROFILE)
    _apply_cli_overrides(raw, overrides)
    _validate(raw)
    return _build_config(raw)


def _apply_cli_overrides(raw: dict[str, Any], overrides: dict[str, Any]) -> None:
    if "expert_mode" in overrides:
        em = overrides["expert_mode"]
        if not isinstance(em, bool):
            raise ConfigError("expert_mode must be a boolean")
        raw["runtime"]["expert_mode"] = em
        if em is True:
            _deep_merge(raw, EXPERT_PROFILE)
        # False 时保持 DEFAULT（不 merge EXPERT_PROFILE）

    flat_targets = {
        "logs_root": ("runtime", "logs_root"),
        "output_root": ("runtime", "output_root"),
        "researcher_model": ("models", "researcher_model"),
        "reporter_model": ("models", "reporter_model"),
        "save_artifact": ("reporting", "save_artifact"),
    }
    for key, path in flat_targets.items():
        if key not in overrides:
            continue
        section, field = path
        raw[section][field] = overrides[key]


def _validate(raw: dict[str, Any]) -> None:
    models = raw["models"]
    if not models.get("researcher_model"):
        raise ConfigError("researcher_model is required")
    if not models.get("reporter_model"):
        raise ConfigError("reporter_model is required")
    if not isinstance(raw["runtime"].get("expert_mode"), bool):
        raise ConfigError("expert_mode must be a boolean")
    if raw["runtime"]["max_loop_steps"] < 1:
        raise ConfigError("max_loop_steps must be greater than zero")
    if not raw["runtime"].get("logs_root"):
        raise ConfigError("logs_root is required")


def _parse_cmd_list_env(key: str) -> tuple[str, ...]:
    raw = os.environ.get(key, "").strip()
    if not raw:
        return ()
    seen: list[str] = []
    for item in raw.split(","):
        cleaned = item.strip().lower()
        if cleaned and cleaned not in seen:
            seen.append(cleaned)
    return tuple(seen)


def _build_sandbox_config() -> SandboxConfig:
    """从 ENGRAM_SANDBOX_* 环境变量构造 SandboxConfig（懒加载，use 为空=禁用）。"""
    raw_profile = os.environ.get("ENGRAM_SANDBOX_LOCAL_PROFILE", "").strip().lower()
    in_docker = Path("/.dockerenv").exists() or os.environ.get("ENGRAM_DOCKER", "").strip() == "1"
    raw_use = os.environ.get("ENGRAM_SANDBOX_USE", "").strip()
    sandbox_url = os.environ.get("ENGRAM_SANDBOX_URL", "").strip()
    if (
        in_docker
        and "DockerSandboxProvider" in raw_use
        and not sandbox_url
        and shutil.which("docker") is None
    ):
        # 容器内无 docker CLI 且未配置 sidecar URL 时，回退为容器内置 LocalSandboxProvider
        raw_use = "engram.backend.agents.sandbox.local.local_sandbox_provider:LocalSandboxProvider"
        local_profile = "container"
    elif raw_profile in ("dev", "container"):
        local_profile = raw_profile
    elif in_docker:
        local_profile = "container"
    else:
        local_profile = "dev"

    return SandboxConfig(
        use=raw_use,
        allow_host_bash=os.environ.get("ENGRAM_SANDBOX_ALLOW_HOST_BASH", "true").lower() != "false",
        image=os.environ.get("ENGRAM_SANDBOX_IMAGE", "ghcr.io/agent-infra/sandbox:latest"),
        port=int(os.environ.get("ENGRAM_SANDBOX_PORT", "18000") or "18000"),
        container_prefix=os.environ.get("ENGRAM_SANDBOX_CONTAINER_PREFIX", "engram-sandbox"),
        executor=os.environ.get("ENGRAM_SANDBOX_EXECUTOR", "local") or "local",  # type: ignore[arg-type]
        wsl_distro=os.environ.get("ENGRAM_SANDBOX_WSL_DISTRO") or None,
        wsl_user=os.environ.get("ENGRAM_SANDBOX_WSL_USER") or None,
        idle_timeout=int(os.environ.get("ENGRAM_SANDBOX_IDLE_TIMEOUT", "600") or "600"),
        replicas=int(os.environ.get("ENGRAM_SANDBOX_REPLICAS", "3") or "3"),
        local_profile=local_profile,  # type: ignore[arg-type]
        workspace_mount=os.environ.get("ENGRAM_SANDBOX_WORKSPACE_MOUNT", "").strip(),
        workspace_mount_target=(
            os.environ.get("ENGRAM_SANDBOX_WORKSPACE_MOUNT_TARGET", "/mnt/engram/project").strip()
            or "/mnt/engram/project"
        ),
        workspace_mount_read_only=(
            os.environ.get("ENGRAM_SANDBOX_WORKSPACE_MOUNT_RO", "false").strip().lower() == "true"
        ),
        sandbox_url=sandbox_url,
        allowed_commands=_parse_cmd_list_env("ENGRAM_SANDBOX_ALLOWED_COMMANDS"),
        blocked_commands=_parse_cmd_list_env("ENGRAM_SANDBOX_BLOCKED_COMMANDS"),
    )


def _build_memory_config() -> MemoryConfig:
    """从 ENGRAM_MEMORY_* 环境变量构造 MemoryConfig（懒加载，use 为空=禁用）。"""
    raw_ttl = os.environ.get("ENGRAM_MEMORY_TTL_SECONDS", "86400").strip() or "86400"
    ttl_seconds = max(0, int(raw_ttl))
    raw_hot_max = os.environ.get("ENGRAM_MEMORY_HOT_MAX_ENTRIES", "50").strip() or "50"
    hot_max_entries = max(1, int(raw_hot_max))
    raw_hot_min = os.environ.get("ENGRAM_MEMORY_HOT_MIN_STRENGTH", "0.35").strip() or "0.35"
    hot_min_strength = max(0.0, min(1.0, float(raw_hot_min)))
    return MemoryConfig(
        use=os.environ.get("ENGRAM_MEMORY_USE", ""),
        storage_path=os.environ.get("ENGRAM_MEMORY_STORAGE_PATH", ".engram/memory"),
        # Redis hot tier (issue 06): ENGRAM_REDIS_URL non-empty ->
        # L3 store built as RedisMemoryStore
        redis_url=os.environ.get("ENGRAM_REDIS_URL", ""),
        ttl_seconds=ttl_seconds,
        hot_max_entries=hot_max_entries,
        hot_min_strength=hot_min_strength,
        enable_recall=os.environ.get("ENGRAM_MEMORY_ENABLE_RECALL", "true").lower() != "false",
        enable_extract=os.environ.get("ENGRAM_MEMORY_ENABLE_EXTRACT", "false").lower() == "true",
        token_budget=int(os.environ.get("ENGRAM_MEMORY_TOKEN_BUDGET", "2000") or "2000"),
        phase2={
            "enabled": os.environ.get("ENGRAM_MEMORY_PHASE2_ENABLED", "false").lower() == "true",
            "trigger_every_n_turns": int(os.environ.get("ENGRAM_MEMORY_PHASE2_TURNS", "3") or "3"),
            "trigger_on_session_end": True,
        },
    )


def _build_config(raw: dict[str, Any]) -> AppConfig:
    return AppConfig(
        name=raw["name"],
        environment=raw["environment"],
        runtime=RuntimeConfig(**raw["runtime"]),
        models=ModelConfig(**raw["models"]),
        tools=ToolConfig(**raw["tools"]),
        middleware=MiddlewareConfig(**raw["middleware"]),
        reporting=ReportingConfig(**raw["reporting"]),
        observability=ObservabilityConfig(**raw["observability"]),
        context_governance=ContextGovernanceConfig(**raw.get("context_governance", {})),
        sandbox=_build_sandbox_config(),
        memory=_build_memory_config(),
    )


def _deep_merge(target: dict[str, Any], patch: dict[str, Any]) -> None:
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            _deep_merge(target[key], value)
        else:
            target[key] = value
