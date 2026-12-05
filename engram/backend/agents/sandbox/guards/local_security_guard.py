from __future__ import annotations

import re
import shlex
from pathlib import Path, PurePosixPath

from engram.backend.agents.sandbox.exceptions import SandboxPermissionError
from engram.backend.agents.sandbox.types import PathMapping

_SYSTEM_PATH_PREFIXES = ("/bin/", "/usr/", "/lib/")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_SHELL_SPLIT_RE = re.compile(r"[;&|<>()]+")
_SHELL_SEGMENT_SPLIT_RE = re.compile(r"\s*(?:&&|\|\||[;|\n])\s*")
_REDIRECT_PREFIX_RE = re.compile(r"^(?:\d*>>?|\d*<)+")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_VAR_EXPANSION_RE = re.compile(
    r"(?:\$[A-Za-z_0-9{@*#?$!-]|%[A-Za-z_][A-Za-z0-9_]*%|![A-Za-z_][A-Za-z0-9_]*!)"
)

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
    # 危险内置命令
    (re.compile(r"\beval\b"), "eval builtin"),
    (re.compile(r"\bexec\b(?!\s*\.py)"), "exec builtin"),
    (re.compile(r"\bsource\b"), "source builtin"),
    # 命令替换 / 进程替换 / 子 shell 分组（Phase 3A fail-closed）
    (re.compile(r"\$\("), "command substitution $(...)"),
    (re.compile(r"`"), "backtick command substitution"),
    (re.compile(r"[<>]\("), "process substitution"),
    (re.compile(r"[\r\n]"), "multiline shell command"),
    (re.compile(r"[(){}]"), "subshell or brace group"),
]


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
    candidates: list[str] = []
    for part in _SHELL_SPLIT_RE.split(token):
        part = _strip_quotes(part.strip())
        if not part:
            continue
        cleaned = _REDIRECT_PREFIX_RE.sub("", part)
        cleaned = _strip_quotes(cleaned)
        if not cleaned:
            continue
        candidates.append(cleaned)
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

    def __init__(self, path_mappings: list[PathMapping]) -> None:
        self._mappings = path_mappings
        writable = next((m for m in path_mappings if not m.read_only), None)
        self._writable_root: Path | None = (
            Path(writable.local_path).resolve() if writable is not None else None
        )

    def _reject_path_traversal(self, path: str, *, operation: str = "validate") -> None:
        if "\x00" in path:
            raise SandboxPermissionError(
                f"null byte in path: {path!r}", path=path, operation=operation
            )
        if _has_traversal_segment(path):
            raise SandboxPermissionError(
                f"path traversal detected: {path}", path=path, operation=operation
            )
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
            raise SandboxPermissionError(
                f"path not in whitelist: {path}", path=path, operation="validate"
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
        if _has_traversal_segment(candidate):
            raise SandboxPermissionError(
                f"command contains path traversal: {candidate}",
                path=candidate,
                operation="validate_command",
            )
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

        # 相对路径边界校验：
        # - 写/重定向场景：必须存在可写工作区挂载，且解析后严禁通过符号链接/junction 逃出工作区
        # - 只读场景：若相对路径对应工作区内已有路径/链接，同样校验解析后不逃出工作区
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
        """Fail-closed 命令语义分析：仅放行白名单内可静态分析的简单命令，拒绝解释器/包装器/cd/未知命令。"""
        try:
            tokens = shlex.split(segment, posix=True)
        except ValueError as exc:
            raise SandboxPermissionError(
                f"command segment unparseable: {segment[:100]}",
                path=segment[:100],
                operation="validate_command",
            ) from exc
        if not tokens:
            return

        # 拒绝前导环境变量赋值（防止 P=/etc/passwd cmd $P 绕过静态分析）
        if _ENV_ASSIGN_RE.match(tokens[0]):
            raise SandboxPermissionError(
                f"shell variable assignment blocked in local sandbox: {tokens[0]}",
                path=segment[:100],
                operation="validate_command",
            )

        raw_cmd = tokens[0]
        if "/" in raw_cmd or "\\" in raw_cmd:
            # 若通过绝对/相对路径调用命令，必须位于系统白名单前缀且 basename 在白名单内
            self._validate_command_candidate(raw_cmd, write=False)
        cmd_name = Path(raw_cmd).name.lower()
        args = tokens[1:]

        # 1. 无条件禁止任何目录切换命令（cd/pushd/popd 会破坏静态相对路径与工作区不变式）
        if cmd_name in _DIR_CHANGE_CMDS:
            raise SandboxPermissionError(
                f"directory change command blocked in local sandbox: {cmd_name}",
                path=segment[:100],
                operation="validate_command",
            )

        # 2. 只读白名单命令：仅放行无文件写入语义的静态可分析命令
        if cmd_name in _SAFE_READ_ONLY_CMDS:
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

        # 4. Fail-closed：任何解释器（python/bash/node/powershell）、包装器（env/xargs/sed）或未知命令一律拒绝
        raise SandboxPermissionError(
            f"command not allowed in local sandbox (fail-closed; use container sandbox or "
            f"disable host bash): {cmd_name}",
            path=segment[:100],
            operation="validate_command",
        )

    def validate_command(self, command: str) -> None:
        """Fail-closed bash 命令校验：危险黑名单 + 禁止变量展开/目录切换 + 仅放行可静态分析白名单命令。

        LocalSandboxProvider 并非 OS/容器级隔离边界；对于任何解释器、包装器、shell 变量展开或无法
        静态验证路径语义的命令一律 fail-closed 拒绝（raise SandboxPermissionError）。
        """
        # 危险模式黑名单（先于 shlex，直接 pattern match 整条命令）
        for pattern, desc in _DANGEROUS_PATTERNS:
            if pattern.search(command):
                raise SandboxPermissionError(
                    f"dangerous command blocked: {desc}",
                    path=command[:100],
                    operation="validate_command",
                )

        # 拒绝任意 shell 变量展开（$VAR / ${VAR} / %VAR% / !VAR!），防止间接构造宿主机或只读路径
        if _VAR_EXPANSION_RE.search(command):
            raise SandboxPermissionError(
                f"shell variable expansion blocked in local sandbox: {command[:100]}",
                path=command[:100],
                operation="validate_command",
            )

        # 检测 shell 输出重定向目标（>、>>、1>、2>、&> 及无空格写法如 echo pwn>/path）：禁止重定向写入只读挂载或系统路径
        redirect_targets: set[str] = set()
        for match in re.finditer(r"(?<!-)(?<!=)>>?\s*([^\s;|&<>]+)", command):
            target = match.group(1).strip("'\"")
            if target:
                redirect_targets.add(target)

        # shlex 解析 → fail-closed（畸形引号直接拒绝）
        try:
            posix_tokens = shlex.split(command, posix=True)
            raw_tokens = shlex.split(command, posix=False)
        except ValueError:
            raise SandboxPermissionError(
                f"command has unparseable quoting: {command[:100]}",
                path=command[:100],
                operation="validate_command",
            )

        for target in redirect_targets:
            for candidate in _extract_path_candidates(target):
                self._validate_command_candidate(candidate, write=True)

        for segment in _SHELL_SEGMENT_SPLIT_RE.split(command):
            if segment.strip():
                self._validate_segment_semantics(segment)

        # 同时扫描 raw_tokens（保留 Windows 反斜杠如 C:\...、..\..\、\Windows\...）与 posix_tokens
        seen: set[str] = set()
        for token in (*raw_tokens, *posix_tokens):
            for candidate in _extract_path_candidates(token):
                if candidate in seen:
                    continue
                seen.add(candidate)
                self._validate_command_candidate(candidate, write=False)
