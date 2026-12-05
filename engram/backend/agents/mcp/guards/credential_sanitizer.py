"""凭证脱敏 — 错误信息、日志与健康状态输出前清洗 secrets。

INVARIANT:
- 正则模式覆盖：
  - user:pass@host 带密码 URL（保留 scheme/host，脱敏 userinfo）
  - ghp_* / gho_* / ghu_* / ghs_* / ghr_* / github_pat_* / sk-* / AIza* / AKIA* / xox*
  - Bearer * / Basic *
  - api_key / token / access_token / secret / password 键值与 JSON 序列化形态（保留 ${VAR} 占位符）
- 动态清洗运行期进程敏感环境变量（`*_API_KEY`/`*_TOKEN`/`*_SECRET`/`*_PASSWORD`/`*_DSN`）及已注册 server.env/headers 明文值
- 同时提供 sanitize_text 与 sanitize_error（SecurityGuard 协议兼容）
"""
from __future__ import annotations

import os
import re
import threading
from collections.abc import Iterable

_REDACTED = "[REDACTED]"
_MIN_ENV_SECRET_LEN = 6
_MIN_EXPLICIT_SECRET_LEN = 3
_TRIVIAL_NON_SECRETS = frozenset({"true", "false", "none", "null", "yes", "no"})
_SENSITIVE_ARG_FLAG_RE = re.compile(
    r"^(?:-p|--?(?:[a-z0-9_-]*[-_])?(?:pass(?:word|wd)?|token|api[-_]?key|apikey|secret|"
    r"auth(?:orization|[-_]?key)?|dsn|database[-_]?url|redis[-_]?url|"
    r"connection[-_]?string|credential))$",
    re.IGNORECASE,
)
_SECRET_ENV_SUFFIXES: tuple[str, ...] = (
    "_api_key",
    "_apikey",
    "_auth_token",
    "_access_token",
    "_refresh_token",
    "_token",
    "_secret_key",
    "_client_secret",
    "_secret",
    "_password",
    "_passwd",
    "_authorization",
    "_dsn",
    "_database_url",
    "_redis_url",
)
_EXACT_SECRET_ENV_NAMES = frozenset({
    "authorization",
    "api_key",
    "apikey",
    "secret",
    "token",
    "password",
    "passwd",
})
_AUTH_SCHEME_PREFIX_RE = re.compile(r"^(?:Bearer|Basic|Token)\s+(.+)$", re.IGNORECASE)

_CREDENTIAL_REPLACEMENTS: list[tuple[re.Pattern[str], str]] = [
    # 带密码 URL：scheme://user:pass@host -> scheme://[REDACTED]@host（保留 ${VAR} 占位符）
    (
        re.compile(
            r"([a-zA-Z][a-zA-Z0-9+.\-]*://)(?!\$\{)([^/\s:@\"']*):(?!\$\{)([^/\s@\"']+)@"
        ),
        rf"\1{_REDACTED}@",
    ),
    # GitHub tokens
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"), _REDACTED),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), _REDACTED),
    # OpenAI / Anthropic / Stripe 等 sk-* API Key
    (re.compile(r"(?<![A-Za-z0-9])sk-(?:ant-|proj-|svcacct-|org-)?[A-Za-z0-9_\-]{12,}"), _REDACTED),
    # Google / AWS / Slack API Keys
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}"), _REDACTED),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), _REDACTED),
    (re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{10,}"), _REDACTED),
    # Bearer / Basic Auth（不脱敏 ${VAR} 占位符）
    (re.compile(r"(?i)\bBearer\s+(?!\$\{)[A-Za-z0-9._\-+/=]+"), _REDACTED),
    (re.compile(r"(?i)\bBasic\s+(?!\$\{)[A-Za-z0-9+/=]{8,}"), _REDACTED),
    # Query / Header / Env / JSON 键值凭据（支持 "api_key": "..." 与 api_key=...，保留 ${VAR} 占位符）
    (
        re.compile(
            r"(?i)\b(x-api-key|api[-_]?key|apikey|access[-_]?token|auth[-_]?token|"
            r"refresh[-_]?token|secret[-_]?key|client[-_]?secret|token|secret|password|passwd)"
            r"([\"']?\s*[=:]\s*[\"']?)(?!\$\{)([^\s'\",;&)}\]]+)([\"']?)"
        ),
        rf"\1\2{_REDACTED}\4",
    ),
]


def _is_sensitive_env_name(name: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    return normalized in _EXACT_SECRET_ENV_NAMES or normalized.endswith(_SECRET_ENV_SUFFIXES)


def _collect_env_secrets() -> list[str]:
    """收集当前进程环境变量中敏感键对应的非空明文值（按长度降序）。"""
    secrets: set[str] = set()
    for name, value in os.environ.items():
        if not value or len(value) < _MIN_ENV_SECRET_LEN:
            continue
        if value.startswith("${") and value.endswith("}"):
            continue
        if _is_sensitive_env_name(name):
            secrets.add(value)
    return sorted(secrets, key=len, reverse=True)


class CredentialSanitizer:
    """凭证脱敏 guard。覆盖结构化正则与运行期敏感环境变量/已注册 server 秘钥值。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._extra_secrets: set[str] = set()

    def register_secrets(self, values: Iterable[str]) -> None:
        """注册运行期 server.env / headers / args 中的敏感明文值（支持短至 3 字符的显式凭据）。"""
        with self._lock:
            for val in values:
                if (
                    isinstance(val, str)
                    and len(val) >= _MIN_EXPLICIT_SECRET_LEN
                    and val.strip().lower() not in _TRIVIAL_NON_SECRETS
                    and not (val.startswith("${") and val.endswith("}"))
                    and val != _REDACTED
                ):
                    self._extra_secrets.add(val)

    def register_mapping(self, mapping: dict[str, str] | None) -> None:
        """扫描 dict（如 server.env / server.headers）并注册敏感键对应的明文值（含连字符头与剥离方案前缀后的裸值）。"""
        if not mapping:
            return
        to_register: list[str] = []
        for name, value in mapping.items():
            if not isinstance(value, str) or len(value) < _MIN_EXPLICIT_SECRET_LEN:
                continue
            if _is_sensitive_env_name(name):
                to_register.append(value)
                scheme_match = _AUTH_SCHEME_PREFIX_RE.match(value.strip())
                if scheme_match:
                    raw_token = scheme_match.group(1).strip()
                    if len(raw_token) >= _MIN_EXPLICIT_SECRET_LEN:
                        to_register.append(raw_token)
        if to_register:
            self.register_secrets(to_register)

    def register_args(self, args: Iterable[str] | None) -> None:
        """扫描 stdio 运行时 args，将分离式 `--password <val>` 与 `--flag=<val>` 中的敏感参数值注册到脱敏器。"""
        if not args:
            return
        to_register: list[str] = []
        pending_sensitive = False
        for arg in args:
            if not isinstance(arg, str):
                pending_sensitive = False
                continue
            if pending_sensitive and not arg.startswith("-"):
                if len(arg) >= _MIN_EXPLICIT_SECRET_LEN:
                    to_register.append(arg)
                pending_sensitive = False
                continue
            pending_sensitive = False
            if arg.startswith("-") and "=" in arg:
                flag_part, val_part = arg.split("=", 1)
                if _SENSITIVE_ARG_FLAG_RE.match(flag_part) and len(val_part) >= _MIN_EXPLICIT_SECRET_LEN:
                    to_register.append(val_part)
                continue
            if _SENSITIVE_ARG_FLAG_RE.match(arg):
                pending_sensitive = True
        if to_register:
            self.register_secrets(to_register)

    def check_env(self, env: dict[str, str]) -> dict[str, str]:
        self.register_mapping(env)
        return env

    def sanitize_text(self, text: str) -> str:
        """清洗文本中的各类凭据（正则 + 动态环境变量与已注册 server 秘钥值）。"""
        if not text:
            return ""
        result = str(text)
        for pattern, repl in _CREDENTIAL_REPLACEMENTS:
            result = pattern.sub(repl, result)
        dynamic_secrets: set[str] = set(_collect_env_secrets())
        with self._lock:
            dynamic_secrets.update(self._extra_secrets)
        for secret in sorted(dynamic_secrets, key=len, reverse=True):
            if secret in result and secret != _REDACTED:
                result = result.replace(secret, _REDACTED)
        return result

    def sanitize_error(self, error_text: str) -> str:
        """正则 + 动态环境变量替换凭证为 [REDACTED]（SecurityGuard 协议接口）。"""
        return self.sanitize_text(error_text)

    def scan_description(self, tool_name: str, description: str) -> bool:
        return False
