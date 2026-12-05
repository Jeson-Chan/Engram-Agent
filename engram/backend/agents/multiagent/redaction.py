"""Multiagent 统一凭据脱敏器（Phase 3A 安全加固）。

覆盖：
- 已注册 provider / 常见凭据环境变量明文值（动态读取 os.environ）
- sk-*（含 sk-ant-* / sk-proj-* / sk-svcacct-* / sk-org-*）
- Bearer / Basic / Authorization Token
- 带用户名密码的 DSN（*://user:pass@* / *://:pass@*）
- GitHub / Google / AWS / Slack 常见 API Key / Token 模式
- api_key= / token= / password= / secret= 键值对
"""
from __future__ import annotations

import os
import re
from collections.abc import Iterable
from dataclasses import replace
from typing import Any

from engram.backend.agents.multiagent.types import ArtifactRef

REDACTED = "[REDACTED]"

_KNOWN_SECRET_ENV_VARS: tuple[str, ...] = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "OPENAI_API_KEY",
    "DEEPSEEK_API_KEY",
    "KIMI_API_KEY",
    "MINIMAX_API_KEY",
    "XIAOMI_API_KEY",
    "ZAI_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "OPENROUTER_API_KEY",
    "GROQ_API_KEY",
    "XAI_API_KEY",
    "MISTRAL_API_KEY",
    "TOGETHER_API_KEY",
    "ENGRAM_MULTIAGENT_PI_API_KEY",
)

_SECRET_ENV_SUFFIXES: tuple[str, ...] = (
    "_API_KEY",
    "_AUTH_TOKEN",
    "_ACCESS_TOKEN",
    "_REFRESH_TOKEN",
    "_TOKEN",
    "_SECRET_KEY",
    "_CLIENT_SECRET",
    "_SECRET",
    "_PASSWORD",
    "_DSN",
    "_DATABASE_URL",
)

_MIN_ENV_SECRET_LEN = 6

# 按精确度与重叠安全性排序
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # 带密码 DSN：scheme://user:pass@host 或 scheme://:pass@host
    (
        re.compile(r"([a-zA-Z][a-zA-Z0-9+.\-]*://[^:/\s@\"']*:)([^@\s\"']+)(@)"),
        rf"\1{REDACTED}\3",
    ),
    # Authorization: Bearer/Basic/Token <secret>
    (
        re.compile(
            r"(?i)(Authorization\s*[:=]\s*(?:Bearer|Basic|Token)\s+)[^\s\"',;)}\]]+"
        ),
        rf"\1{REDACTED}",
    ),
    # Bearer <token> / Basic <token>
    (
        re.compile(r"(?i)(\bBearer\s+)[A-Za-z0-9._\-~+/=]{6,}"),
        rf"\1{REDACTED}",
    ),
    (
        re.compile(r"(?i)(\bBasic\s+)[A-Za-z0-9+/=]{6,}"),
        rf"\1{REDACTED}",
    ),
    # OpenAI / Anthropic / DeepSeek 等 sk-* 密钥（支持前缀如 log_sk-...）
    (
        re.compile(r"(?<![A-Za-z0-9])sk-(?:ant-|proj-|svcacct-|org-)?[A-Za-z0-9_\-]{8,}"),
        REDACTED,
    ),
    # GitHub tokens
    (
        re.compile(
            r"(?<![A-Za-z0-9])(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,})"
        ),
        REDACTED,
    ),
    # Google / Gemini API keys
    (
        re.compile(r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_\-]{20,}"),
        REDACTED,
    ),
    # AWS Access Key ID
    (
        re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}\b"),
        REDACTED,
    ),
    # Slack tokens
    (
        re.compile(r"(?<![A-Za-z0-9])xox[baprs]-[0-9A-Za-z\-]{10,}"),
        REDACTED,
    ),
    # 常见键值对与 JSON 序列化形态：api_key=... / "api_key": "..." / token=... / secret=... / password=...
    (
        re.compile(
            r"(?i)(\b(?:x-api-key|api[_-]?key|apikey|access[_-]?token|auth[_-]?token|"
            r"refresh[_-]?token|secret[_-]?key|client[_-]?secret|token|secret|password|passwd)"
            r"[\"']?\s*[:=]\s*[\"']?)([^\s\"',;)}\]]{6,})([\"']?)"
        ),
        rf"\1{REDACTED}\3",
    ),
)


def _collect_env_secrets() -> list[str]:
    """收集当前进程环境变量中已注册的敏感凭据明文值（按长度降序）。"""
    secrets: set[str] = set()
    for name, value in os.environ.items():
        if not value or len(value) < _MIN_ENV_SECRET_LEN:
            continue
        upper = name.upper()
        if upper in _KNOWN_SECRET_ENV_VARS or upper.endswith(_SECRET_ENV_SUFFIXES):
            secrets.add(value)
    return sorted(secrets, key=len, reverse=True)


def redact_secrets(text: str, *, extra_secrets: Iterable[str] = ()) -> str:
    """对文本中的敏感凭据执行统一脱敏，确保零明文泄漏。"""
    if not text:
        return text

    result = text

    # 1. 先按正则脱敏结构化凭据（DSN / Bearer / sk-* / 常见 API key）
    for pattern, replacement in _SECRET_PATTERNS:
        result = pattern.sub(replacement, result)

    # 2. 再替换已注册环境变量值与调用方显式传入的 extra_secrets（最长优先）
    dynamic_secrets: set[str] = set(_collect_env_secrets())
    for item in extra_secrets:
        if item and len(item) >= 4:
            dynamic_secrets.add(item)

    for secret in sorted(dynamic_secrets, key=len, reverse=True):
        if secret in result and secret != REDACTED:
            result = result.replace(secret, REDACTED)

    return result


def redact_value(value: Any, *, extra_secrets: Iterable[str] = ()) -> Any:
    """递归脱敏字符串、dict、list、tuple 中的敏感凭据。"""
    if isinstance(value, str):
        return redact_secrets(value, extra_secrets=extra_secrets)
    if isinstance(value, dict):
        return {
            k: redact_value(v, extra_secrets=extra_secrets)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [redact_value(v, extra_secrets=extra_secrets) for v in value]
    if isinstance(value, tuple):
        return tuple(redact_value(v, extra_secrets=extra_secrets) for v in value)
    if isinstance(value, ArtifactRef):
        return redact_artifact(value, extra_secrets=extra_secrets)
    return value


def redact_mapping(
    data: dict[str, Any] | None, *, extra_secrets: Iterable[str] = ()
) -> dict[str, Any]:
    """脱敏字典内所有字符串值，返新 dict。"""
    if not data:
        return {}
    return {
        k: redact_value(v, extra_secrets=extra_secrets)
        for k, v in data.items()
    }


def redact_artifact(
    artifact: ArtifactRef, *, extra_secrets: Iterable[str] = ()
) -> ArtifactRef:
    """脱敏 ArtifactRef 的路径与描述字段，防止凭据经产物引用泄漏。"""
    return replace(
        artifact,
        path=redact_secrets(artifact.path, extra_secrets=extra_secrets),
        artifact_type=redact_secrets(artifact.artifact_type, extra_secrets=extra_secrets),
        description=redact_secrets(artifact.description, extra_secrets=extra_secrets),
    )
