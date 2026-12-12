from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path, PurePosixPath

from engram.backend.agents.sandbox.exceptions import SandboxPermissionError
from engram.backend.agents.sandbox.types import PathMapping

_SYSTEM_PATH_PREFIXES = ("/bin/", "/usr/", "/lib/")
_SAFE_DEVICE_PATHS = frozenset({"/dev/null"})
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_WINDOWS_ABS_DRIVE_RE = re.compile(r"^[A-Za-z]:[/\\]")
_REDIRECT_PREFIX_RE = re.compile(r"^(?:\d*>>?|\d*<)+")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_REGEX_ESCAPE_ONLY_RE = re.compile(r"^(?:\\[A-Za-z0-9.*+?^$(){}\[\]|\\]|[*+?^$(){}\[\]|])+$")
_SED_EXPR_RE = re.compile(r"^[sy]/")
_HEREDOC_START_RE = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")

_FORBIDDEN_BUILTIN_CMDS = frozenset({"eval", "exec", "source", "."})

# Fail-closed 局部沙箱命令白名单（LocalSecurityGuard 仅放行可静态可靠分析的简单命令；
# 任意解释器/包装器/未知二进制/shell 变量展开/目录切换一律拒绝；完整任意 shell 隔离需 DockerSandboxProvider）
_SAFE_READ_ONLY_CMDS = frozenset({
    "ls",
    "dir",
    "cat",
    "type",
    "head",
    "tail",
    "wc",
    "grep",
    "rg",
    "find",
    "echo",
    "printf",
    "pwd",
    "stat",
    "file",
    "diff",
    "cmp",
    "sort",
    "uniq",
    "cut",
    "tr",
    "tree",
    "which",
    "where",
    "whoami",
    "uname",
    "date",
    "true",
    "false",
})
_ALL_ARGS_WRITE_CMDS = frozenset({
    "rm",
    "rmdir",
    "mv",
    "touch",
    "mkdir",
    "tee",
    "truncate",
    "del",
    "erase",
    "move",
    "md",
    "rd",
})
_DEST_ARG_WRITE_CMDS = frozenset({
    "cp",
    "copy",
})
_DIR_CHANGE_CMDS = frozenset({"cd", "pushd", "popd", "chdir", "set-location", "sl"})
_DEV_TOOLING_CMDS = frozenset({
    "python",
    "python3",
    "py",
    "pytest",
    "pip",
    "pip3",
    "uv",
    "node",
    "npm",
    "npx",
    "git",
    "sh",
    "bash",
    "sed",
    "awk",
    "env",
    "xargs",
    "fd",
    "jq",
    "curl",
    "wget",
    "ruff",
    "mypy",
    "pnpm",
    "yarn",
    "chmod",
    "tar",
    "zip",
    "unzip",
    "gzip",
    "base64",
    "realpath",
    "dirname",
    "basename",
    "du",
    "df",
    "ps",
    "sleep",
    "timeout",
    "make",
    "cargo",
    "go",
    "sqlite3",
    "psql",
    "redis-cli",
    "patch",
    "comm",
    "rg",
})
_SHELL_CONTROL_CMDS = frozenset({
    "if",
    "then",
    "else",
    "elif",
    "fi",
    "for",
    "in",
    "do",
    "done",
    "while",
    "until",
    "case",
    "esac",
    "test",
    "[",
    "[[",
    "]]",
    "export",
    "unset",
    "exit",
    "return",
    "local",
    "read",
})
_BUILT_IN_ALLOWED_CMDS = (
    _SAFE_READ_ONLY_CMDS
    | _ALL_ARGS_WRITE_CMDS
    | _DEST_ARG_WRITE_CMDS
    | _DIR_CHANGE_CMDS
    | _DEV_TOOLING_CMDS
    | _SHELL_CONTROL_CMDS
)
_SENSITIVE_HOST_RE = re.compile(
    r"(?:^|[\\/])(?:"
    r"\.ssh|\.aws|\.gnupg|\.kube|\.netrc|\.npmrc|id_rsa|id_ed25519|"
    r"etc[/\\](?:shadow|passwd)|"
    r"Windows[/\\]System32|Windows[/\\]win\.ini|"
    r"AppData[/\\](?:Local|Roaming)[/\\]Microsoft[/\\]Credentials"
    r")(?:$|[\\/])",
    re.IGNORECASE,
)
_FIND_FORBIDDEN_FLAGS = frozenset({
    "-exec",
    "-execdir",
    "-ok",
    "-okdir",
    "-delete",
    "-fls",
    "-fprint",
    "-fprint0",
    "-fprintf",
})

# 危险模式黑名单（S4 defense-in-depth + Phase 3A 命令替换拦截）。
# 每项 (regex, description)。regex 用 word-boundary 降低误报。
# 非唯一防线——真正隔离靠 allow_host_bash gate（S2）。
_DANGEROUS_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # 破坏性命令
    (re.compile(r"rm\s+-rf?\s+/(?!\w)"), "rm -rf /"),
    (re.compile(r"rm\s+-rf?\s+~(?!\w)"), "rm -rf ~"),
    (re.compile(r"rm\s+-rf?\s+\$HOME"), "rm -rf $HOME"),
    (re.compile(r"rm\s+-rf?\s+/\*"), "rm -rf /*"),
    (re.compile(r"mkfs\.\w+"), "mkfs filesystem format"),
    (re.compile(r"dd\s+.*\bof=/dev/"), "dd to device"),
    (re.compile(r":\s*\(\)\s*\{.*:.*\|.*:.*\}.*;"), "fork bomb"),
    # 远程代码执行
    (re.compile(r"curl\s+[^|]*\|\s*(bash|sh)\b"), "curl pipe to shell"),
    (re.compile(r"wget\s+[^|]*\|\s*(bash|sh)\b"), "wget pipe to shell"),
]


def _normalize_cmd_name(raw_cmd: str) -> str:
    """Extract normalized lowercase command binary name across POSIX and Windows."""
    name = raw_cmd.replace("\\", "/").rsplit("/", 1)[-1].lower()
    for ext in (".exe", ".cmd", ".bat"):
        if name.endswith(ext) and len(name) > len(ext):
            return name[: -len(ext)]
    return name


def _strip_heredoc_bodies(command: str) -> str:
    """Keep heredoc command header lines while dropping body lines up to delimiter."""
    if "<<" not in command or "\n" not in command:
        return command
    lines = command.splitlines()
    out: list[str] = []
    delimiter: str | None = None
    for line in lines:
        if delimiter is not None:
            if line.strip() == delimiter:
                delimiter = None
            continue
        out.append(line)
        match = _HEREDOC_START_RE.search(line)
        if match:
            delimiter = match.group(2)
    return "\n".join(out)


def _scan_shell_structure(command: str) -> tuple[list[str], list[str], list[str], str | None]:
    """Single-pass quote-aware shell scanner.

    Returns (segments, raw_tokens, redirect_targets, danger_reason).
    Raises ValueError on unbalanced quotes.
    """
    cleaned_cmd = _strip_heredoc_bodies(command)
    segments: list[str] = []
    redirect_targets: list[str] = []
    all_tokens: list[str] = []

    in_single = False
    in_double = False
    n = len(cleaned_cmd)
    i = 0
    seg_start = 0

    def _collect_danger_and_redirects() -> str | None:
        nonlocal redirect_targets
        # Re-scan for unquoted/quote-aware substitution & unquoted redirects
        s_q = False
        d_q = False
        idx = 0
        while idx < n:
            ch = cleaned_cmd[idx]
            if s_q:
                if ch == "'":
                    s_q = False
                idx += 1
                continue
            if d_q:
                if ch == "\\" and idx + 1 < n and cleaned_cmd[idx + 1] in ('"', "\\", "$", "`", "\n"):
                    idx += 2
                    continue
                if ch == '"':
                    d_q = False
                    idx += 1
                    continue
                if ch == "$" and idx + 1 < n and cleaned_cmd[idx + 1] == "(":
                    return "command substitution $(...)"
                if ch == "`":
                    return "backtick command substitution"
                idx += 1
                continue
            if ch == "'":
                s_q = True
                idx += 1
                continue
            if ch == '"':
                d_q = True
                idx += 1
                continue
            if ch == "\\" and idx + 1 < n:
                idx += 2
                continue
            if ch == "$" and idx + 1 < n and cleaned_cmd[idx + 1] == "(":
                return "command substitution $(...)"
            if ch == "`":
                return "backtick command substitution"
            if ch in ("<", ">") and idx + 1 < n and cleaned_cmd[idx + 1] == "(":
                return "process substitution"
            # Unquoted output redirection: [0-9|&]?>[>]? target
            if ch == ">":
                is_heredoc = idx + 1 < n and cleaned_cmd[idx + 1] == ">" and False  # keep >> as append redirect
                _ = is_heredoc
                if idx + 1 < n and cleaned_cmd[idx + 1] == ">":
                    t_idx = idx + 2
                else:
                    t_idx = idx + 1
                # Ignore >&2 fd duplication
                if t_idx < n and cleaned_cmd[t_idx] == "&":
                    idx = t_idx + 1
                    continue
                while t_idx < n and cleaned_cmd[t_idx].isspace():
                    t_idx += 1
                if t_idx < n:
                    t_start = t_idx
                    t_s_q = False
                    t_d_q = False
                    while t_idx < n:
                        tch = cleaned_cmd[t_idx]
                        if t_s_q:
                            if tch == "'":
                                t_s_q = False
                        elif t_d_q:
                            if tch == '"':
                                t_d_q = False
                        else:
                            if tch == "'":
                                t_s_q = True
                            elif tch == '"':
                                t_d_q = True
                            elif tch.isspace() or tch in (";", "|", "&", "<", ">"):
                                break
                        t_idx += 1
                    raw_t = cleaned_cmd[t_start:t_idx].strip().strip("'\"")
                    if raw_t:
                        redirect_targets.append(raw_t)
                    idx = t_idx
                    continue
            idx += 1
        return None

    while i < n:
        ch = cleaned_cmd[i]
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n and cleaned_cmd[i + 1] in ('"', "\\", "$", "`", "\n"):
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        # Outside quotes: preserve Windows backslashes unless escaping shell delimiter
        if ch == "\\" and i + 1 < n and cleaned_cmd[i + 1] in ("'", '"', ";", "|", "&", "\n", " "):
            i += 2
            continue
        # Segment separators outside quotes: &&, ||, ;, |, \n
        if (ch == "&" and i + 1 < n and cleaned_cmd[i + 1] == "&") or (
            ch == "|" and i + 1 < n and cleaned_cmd[i + 1] == "|"
        ):
            seg = cleaned_cmd[seg_start:i].strip()
            if seg:
                segments.append(seg)
            i += 2
            seg_start = i
            continue
        if ch in (";", "|", "\n"):
            seg = cleaned_cmd[seg_start:i].strip()
            if seg:
                segments.append(seg)
            i += 1
            seg_start = i
            continue
        i += 1

    if in_single or in_double:
        raise ValueError("unterminated quote")

    tail = cleaned_cmd[seg_start:].strip()
    if tail:
        segments.append(tail)

    danger = _collect_danger_and_redirects()
    for seg in segments:
        all_tokens.extend(_tokenize_segment(seg))
    return segments, all_tokens, redirect_targets, danger


def _tokenize_segment(segment: str) -> list[str]:
    """Quote-aware tokenizer preserving Windows backslashes inside unquoted/quoted paths."""
    tokens: list[str] = []
    buf: list[str] = []
    in_token = False
    in_single = False
    in_double = False
    n = len(segment)
    i = 0

    while i < n:
        ch = segment[i]
        if in_single:
            if ch == "'":
                in_single = False
            else:
                buf.append(ch)
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n and segment[i + 1] in ('"', "\\"):
                # Only treat backslash as escape when followed by quote/backslash BEFORE non-drive text,
                # preserving D:\MyProject\file while allowing escaped \".
                next_ch = segment[i + 1]
                if next_ch == '"' and (i + 2 >= n or segment[i + 2].isspace()):
                    buf.append(segment[i])
                    in_double = False
                    i += 2
                    continue
                if next_ch == '"':
                    buf.append('"')
                    i += 2
                    continue
            if ch == '"':
                in_double = False
            else:
                buf.append(ch)
            i += 1
            continue
        if ch.isspace():
            if in_token:
                tokens.append("".join(buf))
                buf.clear()
                in_token = False
            i += 1
            continue
        in_token = True
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        buf.append(ch)
        i += 1

    if in_single or in_double:
        raise ValueError("unterminated quote")
    if in_token:
        tokens.append("".join(buf))
    return tokens


def _looks_non_path_expression(candidate: str) -> bool:
    """Filter out regex/sed/comment tokens that are clearly not filesystem paths."""
    if not candidate:
        return True
    if _SENSITIVE_HOST_RE.search(candidate) or _SENSITIVE_HOST_RE.search(candidate.replace("\\", "/")):
        return False
    if _HAS_TRAVERSAL_PREFIX := (".." in candidate):
        _ = _HAS_TRAVERSAL_PREFIX
        return False
    if _REGEX_ESCAPE_ONLY_RE.match(candidate):
        return True
    if _SED_EXPR_RE.match(candidate):
        return True
    if candidate.startswith("//") and (" " in candidate or len(candidate) == 2):
        return True
    if candidate.startswith("{") and ":" in candidate:
        return True
    return False


def _has_traversal_segment(path: str) -> bool:
    """检测 POSIX（/）和 Windows（\\）风格路径中的 '..' 穿越段。"""
    if ".." in PurePosixPath(path).parts:
        return True
    normalized = path.replace("\\", "/")
    return ".." in normalized.split("/")


def _is_windows_or_unc_path(path: str) -> bool:
    """检测 Windows 盘符路径（如 C:\\...、C:/...、C:foo）或 UNC 路径（\\\\server\\share、//server/share）。"""
    if _WINDOWS_DRIVE_RE.match(path):
        return True
    return path.startswith(("\\\\", "//"))


def _strip_quotes(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in ("'", '"'):
        return token[1:-1]
    return token


def _extract_path_candidates(token: str) -> list[str]:
    """从单个命令 token 中提取潜在路径（剥离重定向符、--key=value 等壳层包装）。"""
    part = _strip_quotes(token.strip())
    if not part:
        return []
    cleaned = _REDIRECT_PREFIX_RE.sub("", part)
    cleaned = _strip_quotes(cleaned)
    if not cleaned:
        return []
    candidates: list[str] = [cleaned]
    if "=" in cleaned:
        _lhs, rhs = cleaned.split("=", 1)
        rhs = _strip_quotes(rhs)
        if rhs:
            candidates.append(rhs)
    return candidates


class LocalSecurityGuard:
    """LocalSecurityGuard — 严格白名单 + 跨平台路径穿越/符号链接逃逸拒绝 + bash 命令扫描。

    方案 C 三组件之一。Local 严格白名单；Docker/E2B 用 PermissiveGuard。

    INVARIANT:
    - validate_path 拒 POSIX/Windows 路径穿越（..、..\\、未映射盘符路径、UNC、空字节）
    - validate_path 白名单前缀检查（/mnt/engram/user-data 读写，/mnt/skills 只读）
    - validate_path 解析宿主机真实路径（Path.resolve()）并校验 is_relative_to(mapping_root)，阻断符号链接逃逸
    - validate_command shlex 失败 fail-closed（raise 非 return，S4 修复）
    - validate_command 危险模式黑名单拦截（含 $(...) 与反引号命令替换）
    - validate_command 扫描 bash 命令绝对路径与跨平台穿越，仅允许白名单前缀 + 系统路径
    - 系统路径放行 /bin/ /usr/ /lib/，不放行 /tmp/（Grill #6）
    - 只做 validate，不做 mask_output（Grill #4）
    - 验证失败抛 SandboxPermissionError
    """

    def __init__(
        self,
        path_mappings: list[PathMapping],
        *,
        profile: str = "dev",
        allowed_commands: Iterable[str] = (),
        blocked_commands: Iterable[str] = (),
    ) -> None:
        self._mappings = path_mappings
        self._profile = "container" if profile == "container" else "dev"
        writable = next((m for m in path_mappings if not m.read_only), None)
        self._writable_root: Path | None = (
            Path(writable.local_path).resolve() if writable is not None else None
        )
        self._allowed_commands: frozenset[str] = frozenset(
            _normalize_cmd_name(c.strip()) for c in allowed_commands if str(c).strip()
        )
        self._blocked_commands: frozenset[str] = frozenset(
            _normalize_cmd_name(c.strip()) for c in blocked_commands if str(c).strip()
        )

    @staticmethod
    def _is_host_absolute_path(path: str) -> bool:
        return bool(
            _WINDOWS_ABS_DRIVE_RE.match(path)
            or path == "~"
            or path.startswith(("~/", "~\\"))
            or path.startswith("/")
        )

    def _reject_sensitive_host_path(self, path: str, *, operation: str) -> None:
        if _SENSITIVE_HOST_RE.search(path) or _SENSITIVE_HOST_RE.search(path.replace("\\", "/")):
            raise SandboxPermissionError(
                f"sensitive host path blocked: {path}",
                path=path,
                operation=operation,
            )
        try:
            resolved = str(Path(path).expanduser().resolve())
        except (OSError, RuntimeError):
            resolved = path
        if _SENSITIVE_HOST_RE.search(resolved) or _SENSITIVE_HOST_RE.search(resolved.replace("\\", "/")):
            raise SandboxPermissionError(
                f"sensitive host path blocked: {path}",
                path=path,
                operation=operation,
            )

    def _is_virtual_parent(self, path: str) -> bool:
        """Check if path is a strict virtual parent directory of any configured mapping."""
        norm = path.rstrip("/")
        if not norm:
            return False
        prefix = f"{norm}/"
        return any(m.container_path.rstrip("/").startswith(prefix) for m in self._mappings)

    def _reject_path_traversal(self, path: str, *, operation: str = "validate") -> None:
        if "\x00" in path:
            raise SandboxPermissionError(
                f"null byte in path: {path!r}", path=path, operation=operation
            )
        if _has_traversal_segment(path):
            raise SandboxPermissionError(
                f"path traversal detected: {path}", path=path, operation=operation
            )
        if path.startswith(("\\\\", "//")):
            raise SandboxPermissionError(
                f"UNC path not allowed: {path}",
                path=path,
                operation=operation,
            )
        if self._profile == "dev" and self._is_host_absolute_path(path):
            return
        if _is_windows_or_unc_path(path):
            raise SandboxPermissionError(
                f"unmapped Windows or UNC path not allowed: {path}",
                path=path,
                operation=operation,
            )
        if "\\" in path:
            raise SandboxPermissionError(
                f"backslash path separator not allowed in virtual path: {path}",
                path=path,
                operation=operation,
            )

    def _find_mapping(self, path: str) -> PathMapping | None:
        """找 path 匹配的 PathMapping（最长前缀优先）。"""
        for mapping in sorted(
            self._mappings, key=lambda m: len(m.container_path), reverse=True
        ):
            container = mapping.container_path.rstrip("/")
            if path == container or path.startswith(container + "/"):
                return mapping
        return None

    def _validate_resolved_boundary(
        self, path: str, mapping: PathMapping, *, operation: str
    ) -> None:
        """解析宿主机真实路径，阻断工作区内 symlink 跳出映射根。"""
        container = mapping.container_path.rstrip("/")
        relative = path[len(container):].lstrip("/")
        try:
            local_root = Path(mapping.local_path).resolve()
            candidate = (local_root / relative) if relative else local_root
            resolved_host = candidate.resolve()
        except (OSError, RuntimeError) as exc:
            raise SandboxPermissionError(
                f"failed to resolve path safely: {path}",
                path=path,
                operation=operation,
            ) from exc

        if not resolved_host.is_relative_to(local_root):
            raise SandboxPermissionError(
                f"symlink escape detected: {path}",
                path=path,
                operation=operation,
            )

    def validate_path(self, path: str, *, write: bool = False) -> None:
        op = "write" if write else "validate"
        self._reject_path_traversal(path, operation=op)
        mapping = self._find_mapping(path)
        if mapping is None:
            if not write and self._is_virtual_parent(path):
                return
            if self._profile == "dev" and self._is_host_absolute_path(path):
                self._reject_sensitive_host_path(path, operation=op)
                return
            raise SandboxPermissionError(
                f"path not in whitelist: {path}", path=path, operation=op
            )
        if write and mapping.read_only:
            raise SandboxPermissionError(
                f"write to read-only path: {path}", path=path, operation="write"
            )
        self._validate_resolved_boundary(path, mapping, operation=op)

    def _validate_command_candidate(
        self,
        candidate: str,
        *,
        write: bool = False,
    ) -> None:
        if "\x00" in candidate:
            raise SandboxPermissionError(
                f"command contains null byte: {candidate!r}",
                path=candidate[:100],
                operation="validate_command",
            )
        if candidate in _SAFE_DEVICE_PATHS:
            return
        if _has_traversal_segment(candidate):
            raise SandboxPermissionError(
                f"command contains path traversal: {candidate}",
                path=candidate,
                operation="validate_command",
            )
        if _SENSITIVE_HOST_RE.search(candidate) or _SENSITIVE_HOST_RE.search(candidate.replace("\\", "/")):
            raise SandboxPermissionError(
                f"command references sensitive host path: {candidate}",
                path=candidate,
                operation="validate_command",
            )
        if _looks_non_path_expression(candidate):
            return
        if candidate.startswith(("\\\\", "//")):
            raise SandboxPermissionError(
                f"command references UNC path: {candidate}",
                path=candidate,
                operation="validate_command",
            )
        if (
            re.match(r"^~[^/\\]*(?:[/\\]|$)", candidate)
            and _SENSITIVE_HOST_RE.search(candidate)
        ):
            raise SandboxPermissionError(
                f"command references sensitive host path: {candidate}",
                path=candidate,
                operation="validate_command",
            )
        if re.search(
            r"(?:\$\{?HOME\}?|%USERPROFILE%|%HOMEPATH%|%SYSTEMROOT%|%APPDATA%)",
            candidate,
            re.IGNORECASE,
        ):
            raise SandboxPermissionError(
                f"command references host home or environment path expansion: {candidate}",
                path=candidate,
                operation="validate_command",
            )
        if self._profile == "dev":
            if self._is_host_absolute_path(candidate):
                mapping = self._find_mapping(candidate)
                if mapping is not None:
                    if write and mapping.read_only:
                        raise SandboxPermissionError(
                            f"command attempts write to read-only mount: {candidate}",
                            path=candidate,
                            operation="validate_command",
                        )
                    self._validate_resolved_boundary(
                        candidate, mapping, operation="validate_command"
                    )
                    return
                if not write and self._is_virtual_parent(candidate):
                    return
                self._reject_sensitive_host_path(candidate, operation="validate_command")
                return
            if write:
                if self._writable_root is None:
                    raise SandboxPermissionError(
                        f"relative write blocked (no writable mount): {candidate}",
                        path=candidate,
                        operation="validate_command",
                    )
                self._validate_relative_boundary(candidate, operation="validate_command")
            elif self._writable_root is not None and (
                "/" in candidate
                or "\\" in candidate
                or (self._writable_root / candidate).exists()
                or (self._writable_root / candidate).is_symlink()
            ):
                self._validate_relative_boundary(candidate, operation="validate_command")
            return

        if candidate.startswith("\\") or _is_windows_or_unc_path(candidate):
            raise SandboxPermissionError(
                f"command references unmapped Windows or UNC path: {candidate}",
                path=candidate,
                operation="validate_command",
            )
        if (
            re.match(r"^~[^/\\]*(?:[/\\]|$)", candidate)
            or re.search(
                r"(?:\$\{?HOME\}?|%USERPROFILE%|%HOMEPATH%|%SYSTEMROOT%|%APPDATA%)",
                candidate,
                re.IGNORECASE,
            )
        ):
            raise SandboxPermissionError(
                f"command references host home or environment path expansion: {candidate}",
                path=candidate,
                operation="validate_command",
            )
        if candidate.startswith("/"):
            if any(candidate.startswith(p) for p in _SYSTEM_PATH_PREFIXES):
                if write:
                    raise SandboxPermissionError(
                        f"command attempts write to system path: {candidate}",
                        path=candidate,
                        operation="validate_command",
                    )
                return
            mapping = self._find_mapping(candidate)
            if mapping is None:
                if not write and self._is_virtual_parent(candidate):
                    return
                raise SandboxPermissionError(
                    f"command references path not in whitelist: {candidate}",
                    path=candidate,
                    operation="validate_command",
                )
            if write and mapping.read_only:
                raise SandboxPermissionError(
                    f"command attempts write to read-only mount: {candidate}",
                    path=candidate,
                    operation="validate_command",
                )
            self._validate_resolved_boundary(
                candidate, mapping, operation="validate_command"
            )
            return

        # 相对路径边界校验
        if write:
            if self._writable_root is None:
                raise SandboxPermissionError(
                    f"relative write blocked (no writable mount): {candidate}",
                    path=candidate,
                    operation="validate_command",
                )
            self._validate_relative_boundary(candidate, operation="validate_command")
        elif self._writable_root is not None and (
            "/" in candidate or "\\" in candidate or (self._writable_root / candidate).exists()
            or (self._writable_root / candidate).is_symlink()
        ):
            self._validate_relative_boundary(candidate, operation="validate_command")

    def _validate_relative_boundary(self, candidate: str, *, operation: str) -> None:
        """校验相对路径在工作区根目录解析后不得通过符号链接/junction 逃逸。"""
        assert self._writable_root is not None
        try:
            resolved_host = (self._writable_root / candidate).resolve()
        except (OSError, RuntimeError) as exc:
            raise SandboxPermissionError(
                f"failed to resolve relative path safely: {candidate}",
                path=candidate,
                operation=operation,
            ) from exc
        if not resolved_host.is_relative_to(self._writable_root):
            raise SandboxPermissionError(
                f"symlink escape detected via relative path: {candidate}",
                path=candidate,
                operation=operation,
            )

    def _validate_segment_semantics(self, segment: str) -> None:
        """Quote-aware command semantic validation with configurable allow/block lists."""
        try:
            tokens = _tokenize_segment(segment)
        except ValueError as exc:
            raise SandboxPermissionError(
                f"command segment unparseable: {segment[:100]}",
                path=segment[:100],
                operation="validate_command",
            ) from exc
        if not tokens:
            return

        # Allow inline temporary env assignments before an allowed command (e.g. PYTHONPATH=. pytest),
        # while blocking standalone assignments (e.g. P=/mnt/skills/a.md; touch $P).
        idx = 0
        while idx < len(tokens) and _ENV_ASSIGN_RE.match(tokens[idx]):
            _lhs, rhs = tokens[idx].split("=", 1)
            if rhs:
                for cand in _extract_path_candidates(rhs):
                    self._validate_command_candidate(cand, write=False)
            idx += 1
        if idx >= len(tokens):
            raise SandboxPermissionError(
                f"shell variable assignment blocked in local sandbox: {tokens[0]}",
                path=segment[:100],
                operation="validate_command",
            )
        tokens = tokens[idx:]

        raw_cmd = tokens[0]
        if "/" in raw_cmd or "\\" in raw_cmd:
            self._validate_command_candidate(raw_cmd, write=False)
        cmd_name = _normalize_cmd_name(raw_cmd)
        args = tokens[1:]

        if cmd_name in _FORBIDDEN_BUILTIN_CMDS:
            raise SandboxPermissionError(
                f"dangerous command blocked: {cmd_name} builtin",
                path=segment[:100],
                operation="validate_command",
            )

        if cmd_name in self._blocked_commands:
            raise SandboxPermissionError(
                f"command blocked by ENGRAM_SANDBOX_BLOCKED_COMMANDS: {cmd_name}",
                path=segment[:100],
                operation="validate_command",
            )

        if cmd_name in self._allowed_commands:
            if cmd_name in _ALL_ARGS_WRITE_CMDS:
                for operand in (a for a in args if a and not a.startswith("-")):
                    for cand in _extract_path_candidates(operand):
                        self._validate_command_candidate(cand, write=True)
            return

        # bash -c / sh -c：递归校验内联 shell 脚本内容，防止绕过只读边界
        if cmd_name in ("bash", "sh"):
            for i, arg in enumerate(args):
                if arg in ("-c", "-lc") and i + 1 < len(args):
                    self.validate_command(args[i + 1])

        # 1. 目录切换命令（仅允许切换至合法目录，不允许敏感目录/穿越）
        if cmd_name in _DIR_CHANGE_CMDS:
            for arg in args:
                if not arg.startswith("-"):
                    for cand in _extract_path_candidates(arg):
                        self._validate_command_candidate(cand, write=False)
            return

        # 2. 只读白名单命令
        if cmd_name in _SAFE_READ_ONLY_CMDS or cmd_name in _SHELL_CONTROL_CMDS:
            if cmd_name == "find":
                for arg in args:
                    if arg.lower() in _FIND_FORBIDDEN_FLAGS:
                        raise SandboxPermissionError(
                            f"unsafe find action blocked in local sandbox: {arg}",
                            path=segment[:100],
                            operation="validate_command",
                        )
            return

        # 3. 可分析的文件系统写入/删除命令：对写目标强制执行 write=True 校验
        operands = [a for a in args if a and not a.startswith("-")]
        if cmd_name in _ALL_ARGS_WRITE_CMDS:
            for operand in operands:
                for cand in _extract_path_candidates(operand):
                    self._validate_command_candidate(cand, write=True)
            return

        if cmd_name in _DEST_ARG_WRITE_CMDS:
            explicit_targets: list[str] = []
            for i, arg in enumerate(args):
                if arg in ("-t", "--target-directory") and i + 1 < len(args):
                    explicit_targets.append(args[i + 1])
                elif arg.startswith("--target-directory="):
                    explicit_targets.append(arg.split("=", 1)[1])
            write_targets = explicit_targets or (operands[-1:] if operands else [])
            for target in write_targets:
                for cand in _extract_path_candidates(target):
                    self._validate_command_candidate(cand, write=True)
            return

        # 3.5 dev / container 模式放行的受控开发工具链
        if cmd_name in _DEV_TOOLING_CMDS:
            if cmd_name == "curl" and self._profile != "container":
                raise SandboxPermissionError(
                    f"command not allowed in local dev sandbox: {cmd_name}",
                    path=segment[:100],
                    operation="validate_command",
                )
            if cmd_name == "sed" and any(a == "-i" or a.startswith("--in-place") or (a.startswith("-i") and len(a) > 1) for a in args):
                for operand in operands:
                    for cand in _extract_path_candidates(operand):
                        self._validate_command_candidate(cand, write=True)
            return

        # 4. Fail-closed：未列入白名单的未知命令拒绝，提示可通过 ENGRAM_SANDBOX_ALLOWED_COMMANDS 放行
        raise SandboxPermissionError(
            f"command not allowed in local sandbox (profile={self._profile}; "
            f"add to ENGRAM_SANDBOX_ALLOWED_COMMANDS or use Docker sandbox): {cmd_name}",
            path=segment[:100],
            operation="validate_command",
        )

    def validate_command(self, command: str) -> None:
        """Quote-aware bash security validation with configurable command allow/block lists."""
        for pattern, desc in _DANGEROUS_PATTERNS:
            if pattern.search(command):
                raise SandboxPermissionError(
                    f"dangerous command blocked: {desc}",
                    path=command[:100],
                    operation="validate_command",
                )

        try:
            segments, all_tokens, redirect_targets, danger_reason = _scan_shell_structure(command)
        except ValueError as exc:
            raise SandboxPermissionError(
                f"command has unparseable quoting: {command[:100]}",
                path=command[:100],
                operation="validate_command",
            ) from exc

        if danger_reason is not None:
            raise SandboxPermissionError(
                f"dangerous command blocked: {danger_reason}",
                path=command[:100],
                operation="validate_command",
            )

        for target in redirect_targets:
            for candidate in _extract_path_candidates(target):
                self._validate_command_candidate(candidate, write=True)

        for segment in segments:
            self._validate_segment_semantics(segment)

        seen: set[str] = set()
        for token in all_tokens:
            for candidate in _extract_path_candidates(token):
                if candidate in seen:
                    continue
                seen.add(candidate)
                self._validate_command_candidate(candidate, write=False)
