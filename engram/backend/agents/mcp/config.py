"""MCP 配置层 — YAML 加载 + ${ENV} 插值 + .env 开关。

INVARIANT:
- ENGRAM_MCP_ENABLED=false（缺省）→ 不加载 MCP，build_mcp_manager 返 None
- ENGRAM_MCP_CONFIG_PATH 缺省 .engram/mcp_servers.yaml，相对项目根
- YAML 内 ${VAR} 从宿主 env 插值
- 文件不存在 / 解析失败 → 返空 McpConfig，不抛，logger 降级
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml

from engram.backend.agents.mcp.guards.credential_sanitizer import CredentialSanitizer

logger = logging.getLogger(__name__)

_DEFAULT_CONFIG_PATH = ".engram/mcp_servers.yaml"
_PROJECT_ROOT = Path(__file__).resolve().parents[4]
_ENV_PATTERN = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)\}")
_ENV_PLACEHOLDER_FULL_RE = re.compile(r"^\$\{[A-Z_][A-Z0-9_]*\}$")
_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:^|[_-])(api[-_]?key|token|secret|password|passwd|authorization|dsn|database[-_]?url|redis[-_]?url|connection[-_]?string)$"
)
_SANITIZER = CredentialSanitizer()

_CREDENTIAL_VALUE_PATTERNS = [
    re.compile(r"^(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}$"),
    re.compile(r"^github_pat_[A-Za-z0-9_]{20,}$"),
    re.compile(r"^sk-[A-Za-z0-9_\-]{12,}$"),
    re.compile(r"^AIza[0-9A-Za-z_\-]{20,}$"),
    re.compile(r"^AKIA[0-9A-Z]{16}$"),
    re.compile(r"^xox[baprs]-[A-Za-z0-9\-]{10,}$"),
    re.compile(r"(?i)^Bearer\s+(?!\$\{)[A-Za-z0-9._\-+/=]+$"),
    re.compile(r"(?i)^Basic\s+(?!\$\{)[A-Za-z0-9+/=]{8,}$"),
    re.compile(r"(?i)^token=(?!\$\{)[A-Za-z0-9._\-]+$"),
    re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://(?!\$\{)[^/\s:@]*:(?!\$\{)[^/\s@]+@"),
]


@dataclass
class McpServerConfig:
    """单个 MCP server 配置。

    transport=stdio → command/args/env
    transport=sse|http → url/headers
    enabled=false → 跳过不连接
    include/exclude → 工具过滤（include 优先）
    """
    name: str
    transport: Literal["stdio", "sse", "http"]
    command: str | None = None
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    enabled: bool = True
    timeout: int = 300
    connect_timeout: int = 60
    include_tools: list[str] = field(default_factory=list)
    exclude_tools: list[str] = field(default_factory=list)


@dataclass
class McpConfig:
    """MCP 管理模块顶层配置。

    servers: {name: McpServerConfig}
    fallback_chains: {tool_name: [server:tool, ...]} — 主→备链，熔断器 open 时 fallback
    core_tools: 启动时必加载工具名（避免全量占上下文）
    tool_metadata: {tool_name: {typical_output_tokens, source}} — 供外化层调阈值
    """
    servers: dict[str, McpServerConfig] = field(default_factory=dict)
    fallback_chains: dict[str, list[str]] = field(default_factory=dict)
    core_tools: list[str] = field(default_factory=list)
    tool_metadata: dict[str, dict] = field(default_factory=dict)


def _interpolate_env(value: str) -> str:
    """${VAR} → os.environ[VAR]，未设则原样保留。"""
    def _replace(match: re.Match[str]) -> str:
        var = match.group(1)
        return os.environ.get(var, match.group(0))
    return _ENV_PATTERN.sub(_replace, value)


def _interpolate_recursive(obj: object) -> object:
    """递归插值 str / list / dict。"""
    if isinstance(obj, str):
        return _interpolate_env(obj)
    if isinstance(obj, list):
        return [_interpolate_recursive(item) for item in obj]
    if isinstance(obj, dict):
        return {k: _interpolate_recursive(v) for k, v in obj.items()}
    return obj


def _parse_server(name: str, raw: dict) -> McpServerConfig:
    """dict → McpServerConfig，字段校验宽松。YAML 空值（env:）解析为 None，defensive 处理。"""
    transport = raw.get("transport", "stdio")
    if transport not in ("stdio", "sse", "http"):
        logger.warning("server %s transport=%s invalid, fallback stdio", name, transport)
        transport = "stdio"
    tools_raw = raw.get("tools") or {}
    return McpServerConfig(
        name=name,
        transport=transport,
        command=raw.get("command"),
        args=list(raw.get("args") or []),
        env=dict(raw.get("env") or {}),
        url=raw.get("url"),
        headers=dict(raw.get("headers") or {}),
        enabled=bool(raw.get("enabled", True)),
        timeout=int(raw.get("timeout", 300)),
        connect_timeout=int(raw.get("connect_timeout", 60)),
        include_tools=list(tools_raw.get("include") or []),
        exclude_tools=list(tools_raw.get("exclude") or []),
    )


def _resolve_config_path(config_path: str | None = None) -> Path:
    """解析 MCP 配置文件路径：相对路径锚定到项目根目录而非 CWD。"""
    if config_path is None:
        config_path = os.environ.get("ENGRAM_MCP_CONFIG_PATH", _DEFAULT_CONFIG_PATH)
    path = Path(config_path)
    if not path.is_absolute():
        path = (_PROJECT_ROOT / path).resolve()
    return path


def load_mcp_config(config_path: str | None = None) -> McpConfig:
    """从 YAML 加载 McpConfig。

    config_path 缺省走 .env ENGRAM_MCP_CONFIG_PATH，再缺省 .engram/mcp_servers.yaml。
    文件不存在 / 解析失败 → 空 McpConfig，不抛。
    """
    path = _resolve_config_path(config_path)
    if not path.exists():
        logger.warning("MCP config not found: %s, skip loading", path)
        return McpConfig()
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (yaml.YAMLError, OSError) as exc:
        logger.error("MCP config parse failed: %s", _SANITIZER.sanitize_text(str(exc)))
        return McpConfig()
    if not isinstance(raw, dict):
        logger.error("MCP config root not dict: %s", type(raw).__name__)
        return McpConfig()
    raw_loaded = _interpolate_recursive(raw)
    if not isinstance(raw_loaded, dict):
        return McpConfig()
    servers_raw = raw_loaded.get("servers") or {}
    servers = {name: _parse_server(name, spec) for name, spec in servers_raw.items() if isinstance(spec, dict)}
    fallback_chains = {k: list(v) for k, v in (raw_loaded.get("fallback_chains") or {}).items() if isinstance(v, list)}
    core_tools = list(raw_loaded.get("core_tools") or [])
    tool_metadata = {k: dict(v) for k, v in (raw_loaded.get("tool_metadata") or {}).items() if isinstance(v, dict)}
    logger.info(
        "MCP config loaded: %d servers, %d fallback_chains, %d core_tools",
        len(servers), len(fallback_chains), len(core_tools),
    )
    return McpConfig(
        servers=servers,
        fallback_chains=fallback_chains,
        core_tools=core_tools,
        tool_metadata=tool_metadata,
    )


def _is_credential_value(value: str, key: str = "") -> bool:
    """检测值（或敏感键名下的明文值）是否匹配凭证模式。"""
    if not isinstance(value, str) or not value:
        return False
    if _ENV_PLACEHOLDER_FULL_RE.match(value):
        return False
    if any(p.match(value) for p in _CREDENTIAL_VALUE_PATTERNS):
        return True
    if _SANITIZER.sanitize_text(value) != value:
        return True
    return bool(key and _SENSITIVE_KEY_RE.search(key))


def _to_env_placeholder(key: str) -> str:
    """key → ${KEY_UPPERCASE} 占位符（非法变量字符统一转 _）。"""
    normalized = re.sub(r"[^A-Z0-9_]", "_", key.upper())
    return f"${{{normalized}}}"


def _sanitize_url_for_persist(url: str | None) -> str:
    """脱敏持久化 URL 中的内嵌凭据（user:pass@host / ?token= / ?api_key=）。"""
    if not url:
        return ""
    return _SANITIZER.sanitize_text(url)


def _preserve_placeholder(current_value: str, disk_raw_value: object) -> str | None:
    """若磁盘既有未插值字段含 ${VAR} 且插值结果等于当前内存值，则保留原始 ${VAR} 占位符。"""
    if (
        isinstance(disk_raw_value, str)
        and _ENV_PATTERN.search(disk_raw_value)
        and _interpolate_env(disk_raw_value) == current_value
    ):
        return disk_raw_value
    return None


_SENSITIVE_ARG_FLAG_RE = re.compile(
    r"^(?:-p|--?(?:[a-z0-9_-]*[-_])?(?:pass(?:word|wd)?|token|api[-_]?key|apikey|secret|"
    r"auth(?:orization|[-_]?key)?|dsn|database[-_]?url|redis[-_]?url|"
    r"connection[-_]?string|credential))$",
    re.IGNORECASE,
)


def _is_sensitive_arg_flag(flag: str) -> bool:
    return bool(_SENSITIVE_ARG_FLAG_RE.match(flag))


def _sanitize_arg_list(args: list[str], disk_args: list[object]) -> list[str]:
    """脱敏 stdio args：支持内嵌凭据、--flag=value 与分离式 --password <val> 成对脱敏。"""
    sanitized: list[str] = []
    pending_sensitive_flag: str | None = None
    for idx, arg in enumerate(args):
        disk_arg = disk_args[idx] if idx < len(disk_args) else None
        preserved = _preserve_placeholder(arg, disk_arg)
        if pending_sensitive_flag is not None and not arg.startswith("-"):
            if preserved is not None:
                sanitized.append(preserved)
            elif _ENV_PLACEHOLDER_FULL_RE.match(arg.strip()):
                sanitized.append(arg)
            else:
                sanitized.append(_to_env_placeholder(pending_sensitive_flag.lstrip("-")))
            pending_sensitive_flag = None
            continue
        pending_sensitive_flag = None

        if preserved is not None:
            sanitized.append(preserved)
            continue

        if arg.startswith("-") and "=" in arg:
            flag_part, val_part = arg.split("=", 1)
            if _is_sensitive_arg_flag(flag_part) and val_part and not _ENV_PLACEHOLDER_FULL_RE.match(
                val_part.strip()
            ):
                sanitized.append(f"{flag_part}={_to_env_placeholder(flag_part.lstrip('-'))}")
                continue

        if _is_sensitive_arg_flag(arg):
            sanitized.append(arg)
            pending_sensitive_flag = arg
            continue

        sanitized.append(_SANITIZER.sanitize_text(arg))
    return sanitized


def _sanitize_server_dict(
    server: McpServerConfig,
    existing_raw: dict | None = None,
) -> dict:
    """McpServerConfig → dict，敏感值转 ${VAR} 占位符，URL 与 args 内嵌凭据脱敏。

    若提供 existing_raw（磁盘未插值原始 YAML），对未改动的含 ${VAR} 字段保留原占位符，
    防止 load_mcp_config 插值后经 save_mcp_config 将秘钥明文写回磁盘。
    """
    existing = existing_raw if isinstance(existing_raw, dict) else {}
    raw: dict = {
        "transport": server.transport,
        "enabled": server.enabled,
        "timeout": server.timeout,
        "connect_timeout": server.connect_timeout,
    }
    if server.transport == "stdio":
        raw["command"] = server.command or ""
        raw_args = existing.get("args")
        disk_args: list[object] = list(raw_args) if isinstance(raw_args, list) else []
        raw["args"] = _sanitize_arg_list(list(server.args), disk_args)
        if server.env:
            raw_env = existing.get("env")
            disk_env: dict[str, Any] = raw_env if isinstance(raw_env, dict) else {}
            env_out: dict[str, str] = {}
            for k, v in server.env.items():
                preserved = _preserve_placeholder(v, disk_env.get(k))
                if preserved is not None:
                    env_out[k] = preserved
                elif _is_credential_value(v, k):
                    env_out[k] = _to_env_placeholder(k)
                else:
                    env_out[k] = _SANITIZER.sanitize_text(v)
            raw["env"] = env_out
    else:
        preserved_url = _preserve_placeholder(server.url or "", existing.get("url"))
        raw["url"] = (
            preserved_url if preserved_url is not None else _sanitize_url_for_persist(server.url)
        )
        if server.headers:
            raw_headers = existing.get("headers")
            disk_headers: dict[str, Any] = raw_headers if isinstance(raw_headers, dict) else {}
            headers_out: dict[str, str] = {}
            for k, v in server.headers.items():
                preserved = _preserve_placeholder(v, disk_headers.get(k))
                if preserved is not None:
                    headers_out[k] = preserved
                elif _is_credential_value(v, k):
                    headers_out[k] = _to_env_placeholder(k)
                else:
                    headers_out[k] = _SANITIZER.sanitize_text(v)
            raw["headers"] = headers_out
    if server.include_tools:
        raw["tools"] = {"include": list(server.include_tools)}
        if server.exclude_tools:
            raw["tools"]["exclude"] = list(server.exclude_tools)
    elif server.exclude_tools:
        raw["tools"] = {"exclude": list(server.exclude_tools)}
    return raw


def _read_existing_raw_servers(path: Path) -> dict[str, dict]:
    """读取磁盘未插值原始 YAML 的 servers 段，用于写回时保留既有 ${VAR} 占位符。"""
    if not path.is_file():
        return {}
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return {}
    if not isinstance(loaded, dict):
        return {}
    servers = loaded.get("servers")
    return servers if isinstance(servers, dict) else {}


def save_mcp_config(config: McpConfig, config_path: str | None = None) -> None:
    """写回 McpConfig 到 YAML。敏感信息转 ${VAR} 占位符并保留既有未改动的 ${VAR}。

    config_path 缺省走 .env ENGRAM_MCP_CONFIG_PATH，再缺省 .engram/mcp_servers.yaml。
    写失败 logger.error，不抛。
    """
    path = _resolve_config_path(config_path)
    existing_servers = _read_existing_raw_servers(path)
    data: dict[str, Any] = {
        "servers": {
            name: _sanitize_server_dict(s, existing_raw=existing_servers.get(name))
            for name, s in config.servers.items()
        },
    }
    if config.fallback_chains:
        data["fallback_chains"] = config.fallback_chains
    if config.core_tools:
        data["core_tools"] = list(config.core_tools)
    if config.tool_metadata:
        data["tool_metadata"] = config.tool_metadata
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
        logger.info("MCP config saved: %d servers", len(config.servers))
    except (OSError, yaml.YAMLError) as exc:
        logger.error("MCP config save failed: %s", _SANITIZER.sanitize_text(str(exc)))
