from __future__ import annotations

import contextlib
import fnmatch
import os
import re
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

from engram.backend.agents.sandbox.exceptions import (
    SandboxCommandError,
    SandboxFileNotFoundError,
    SandboxPermissionError,
    SandboxRuntimeError,
)
from engram.backend.agents.sandbox.types import GrepMatch, PathMapping
from engram.backend.agents.sandbox.utils.search import (
    DEFAULT_LINE_SUMMARY_LENGTH,
    DEFAULT_MAX_FILE_SIZE_BYTES,
    IGNORE_PATTERNS,
)

_EXEC_TIMEOUT_SECONDS = 600

# S10: ReDoS 防护
_MAX_REGEX_PATTERN_LENGTH = 200
# 检测嵌套量词：(group with quantifier) followed by quantifier — ReDoS 经典模式
_NESTED_QUANTIFIER_RE = re.compile(r"\([^)]*[+*?][^)]*\)[+*?]")


def _validate_regex_pattern(pattern: str) -> None:
    """ReDoS 防护：拒绝超长 pattern + 嵌套量词（如 (a+)+）。

    Python re 无 timeout 机制，用户控制 pattern + 无防护 = 灾难回溯 DoS。
    """
    if len(pattern) > _MAX_REGEX_PATTERN_LENGTH:
        raise ValueError(
            f"regex pattern too long ({len(pattern)} > {_MAX_REGEX_PATTERN_LENGTH} chars)"
        )
    if _NESTED_QUANTIFIER_RE.search(pattern):
        raise ValueError(
            f"potential ReDoS pattern (nested quantifier): {pattern[:50]}"
        )


def _is_path_ignored(file_path: Path, root: Path) -> bool:
    """检查路径的任一部分是否匹配 IGNORE_PATTERNS（含目录名如 .git）。"""
    try:
        rel = file_path.relative_to(root)
    except ValueError:
        return False
    for part in rel.parts:
        for pat in IGNORE_PATTERNS:
            if fnmatch.fnmatch(part, pat):
                return True
    return False


def _terminate_process_tree(proc: subprocess.Popen[str]) -> None:
    """强制终止超时进程及其所有子进程，并关闭管道释放句柄，避免孤儿进程残留。"""
    pid = proc.pid
    killed_via_psutil = False
    try:
        import psutil

        try:
            parent = psutil.Process(pid)
            children = parent.children(recursive=True)
            for child in children:
                with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
                    child.kill()
            with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
                parent.kill()
            psutil.wait_procs([*children, parent], timeout=3)
            killed_via_psutil = True
        except psutil.NoSuchProcess:
            killed_via_psutil = True
    except (ImportError, OSError):
        killed_via_psutil = False

    if sys.platform != "win32":
        # POSIX 下无论 psutil 是否存在都尝试杀整个进程组，兜底已孤儿化的同组子进程
        with contextlib.suppress(OSError):
            os.killpg(os.getpgid(pid), signal.SIGKILL)

    if not killed_via_psutil:
        if sys.platform == "win32":
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
        with contextlib.suppress(OSError):
            proc.kill()

    for pipe in (proc.stdout, proc.stderr, proc.stdin):
        if pipe is not None:
            with contextlib.suppress(OSError):
                pipe.close()
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        proc.wait(timeout=5)


def _find_windows_bash() -> str | None:
    """Locate Git Bash on Windows (checking git installation & standard paths; avoiding System32 stub)."""
    candidates: list[str] = [
        r"C:\Program Files\Git\bin\bash.exe",
        r"C:\Program Files\Git\usr\bin\bash.exe",
        r"C:\Program Files (x86)\Git\bin\bash.exe",
    ]
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        candidates.append(str(Path(local_app) / "Programs" / "Git" / "bin" / "bash.exe"))
        candidates.append(str(Path(local_app) / "Programs" / "Git" / "usr" / "bin" / "bash.exe"))
    git_exe = shutil.which("git")
    if git_exe:
        git_root = Path(git_exe).resolve().parent.parent
        candidates.append(str(git_root / "bin" / "bash.exe"))
        candidates.append(str(git_root / "usr" / "bin" / "bash.exe"))
    for candidate in candidates:
        if Path(candidate).is_file():
            return candidate
    found = shutil.which("bash")
    if found and "system32" not in found.lower():
        return found
    return None


class LocalRuntime:
    """LocalRuntime — subprocess 裸执行 + Python 标准库文件操作。

    方案 C 三组件之一。只负责裸执行，不知路径翻译、不做安全检查。
    全抛 SandboxError 子类（Grill #5），包装内置异常。

    INVARIANT:
    - exec_command 用 subprocess.Popen(shell=True)，超时强制终止整个进程树并回收句柄
    - allow_host_bash=False 时 exec_command 直接 raise SandboxRuntimeError（绝不启动子进程，S2 安全加固）
    - 文件操作捕获 FileNotFoundError → SandboxFileNotFoundError，PermissionError → SandboxPermissionError
    - grep 用 IGNORE_PATTERNS 过滤 + DEFAULT_MAX_FILE_SIZE_BYTES 跳过大文件
    - close no-op（subprocess 无持久连接）
    - 无 write_file 80KB 限制（Grill #7：裸执行不关心 LLM chunk 大小，Stage 3 工具层加）
    """

    def __init__(
        self,
        allow_host_bash: bool = True,
        timeout_seconds: float = _EXEC_TIMEOUT_SECONDS,
        working_dir: str | Path | None = None,
        path_mappings: list[PathMapping] | None = None,
    ) -> None:
        self._allow_host_bash = allow_host_bash
        self._timeout_seconds = timeout_seconds
        self._working_dir: Path | None = (
            Path(working_dir).resolve() if working_dir is not None else None
        )
        self._path_mappings: list[PathMapping] = list(path_mappings or [])

    def exec_command(self, command: str) -> str:
        if not self._allow_host_bash:
            raise SandboxRuntimeError(
                "host bash is disabled (ENGRAM_SANDBOX_ALLOW_HOST_BASH=false)"
            )
        child_env = os.environ.copy()
        child_env.setdefault("PYTHONUTF8", "1")
        child_env.setdefault("PYTHONIOENCODING", "utf-8")
        popen_kwargs: dict[str, Any] = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "env": child_env,
        }
        if self._working_dir is not None:
            if not self._working_dir.exists():
                self._working_dir.mkdir(parents=True, exist_ok=True)
            popen_kwargs["cwd"] = str(self._working_dir)
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            bash_exe = _find_windows_bash()
            if bash_exe:
                popen_args: str | list[str] = [bash_exe, "-c", command]
                popen_kwargs["shell"] = False
            else:
                popen_args = command
                popen_kwargs["shell"] = True
        else:
            popen_kwargs["start_new_session"] = True
            popen_args = command
            popen_kwargs["shell"] = True

        proc = subprocess.Popen(popen_args, **popen_kwargs)
        try:
            stdout, stderr = proc.communicate(timeout=self._timeout_seconds)
        except subprocess.TimeoutExpired as exc:
            _terminate_process_tree(proc)
            raise SandboxCommandError(
                "command timed out", command=command, exit_code=None
            ) from exc
        except BaseException:
            _terminate_process_tree(proc)
            raise
        out_text = (stdout or "").strip()
        err_text = (stderr or "").strip()
        if proc.returncode != 0:
            detail_parts = [f"command failed with exit code {proc.returncode}"]
            if err_text:
                detail_parts.append(f"stderr: {err_text[:2000]}")
            if out_text:
                detail_parts.append(f"stdout: {out_text[:4000]}")
            raise SandboxCommandError(
                "\n".join(detail_parts),
                command=command,
                exit_code=proc.returncode,
            )
        if err_text:
            return f"{out_text}\n[stderr]\n{err_text}" if out_text else f"[stderr]\n{err_text}"
        return stdout or ""

    def read_file(self, path: str) -> str:
        try:
            return Path(path).read_text(encoding="utf-8")
        except FileNotFoundError as exc:
            raise SandboxFileNotFoundError(
                f"file not found: {path}", path=path, operation="read"
            ) from exc
        except PermissionError as exc:
            raise SandboxPermissionError(
                f"permission denied: {path}", path=path, operation="read"
            ) from exc

    def write_file(self, path: str, content: str, append: bool = False) -> None:
        try:
            p = Path(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            if append:
                with p.open("a", encoding="utf-8") as f:
                    f.write(content)
            else:
                p.write_text(content, encoding="utf-8")
        except PermissionError as exc:
            raise SandboxPermissionError(
                f"permission denied: {path}", path=path, operation="write"
            ) from exc

    @staticmethod
    def _is_within_root(target: Path, root_resolved: Path) -> bool:
        """校验解析符号链接/Junction 后的真实目标路径是否仍在 root_resolved 边界内。"""
        try:
            resolved = target.resolve(strict=False)
        except OSError:
            return False
        try:
            return resolved.is_relative_to(root_resolved)
        except ValueError:
            return False

    def list_dir(self, path: str, max_depth: int = 2, max_entries: int = 1000) -> list[str]:
        """BFS 剪枝遍历——os.scandir 按层下钻，超 max_depth 不递归，超 max_entries 截断。

        S9: 替代 rglob("*") 先全遍历再过滤的反模式——node_modules 10 万文件不再 DoS。
        Phase 3A: 所有条目校验符号链接解析边界，禁止通过 symlink/junction 逃逸列举宿主文件。
        """
        try:
            virtual_children = self._virtual_parent_children(path)
            if virtual_children is not None:
                return virtual_children[:max_entries]
            root = Path(path)
            if not root.exists():
                raise SandboxFileNotFoundError(
                    f"dir not found: {path}", path=path, operation="list_dir"
                )
            root_resolved = root.resolve()
            entries: list[str] = []
            self._scan_bfs(root, root_resolved, root, 1, max_depth, max_entries, entries)
            return sorted(entries)
        except PermissionError as exc:
            raise SandboxPermissionError(
                f"permission denied: {path}", path=path, operation="list_dir"
            ) from exc

    def _virtual_parent_children(self, path: str) -> list[str] | None:
        """List immediate virtual mount names when path is a virtual parent prefix."""
        if not self._path_mappings:
            return None
        norm = path.rstrip("/")
        prefix = f"{norm}/"
        children: set[str] = set()
        for m in self._path_mappings:
            target = m.container_path.rstrip("/")
            if target.startswith(prefix):
                rest = target[len(prefix):]
                first_seg = rest.split("/", 1)[0]
                if first_seg:
                    children.add(first_seg)
        return sorted(children) if children else None

    @staticmethod
    def _scan_bfs(
        root: Path, root_resolved: Path, current: Path, depth: int, max_depth: int,
        max_entries: int, entries: list[str],
    ) -> None:
        """BFS 递归扫描——depth = 当前层条目的路径段数（root 直接子项 depth=1）。"""
        if depth > max_depth or len(entries) >= max_entries:
            return
        try:
            with os.scandir(current) as it:
                for entry in sorted(it, key=lambda e: e.name):
                    if len(entries) >= max_entries:
                        return
                    entry_path = Path(entry.path)
                    if not LocalRuntime._is_within_root(entry_path, root_resolved):
                        continue
                    rel = str(entry_path.relative_to(root))
                    entries.append(rel)
                    if entry.is_dir(follow_symlinks=False) and depth < max_depth:
                        LocalRuntime._scan_bfs(
                            root, root_resolved, entry_path, depth + 1, max_depth, max_entries, entries,
                        )
        except (PermissionError, OSError):
            pass  # 跳过不可读目录

    def glob(
        self,
        path: str,
        pattern: str,
        *,
        include_dirs: bool = False,
        max_results: int = 200,
    ) -> tuple[list[str], bool]:
        try:
            root = Path(path)
            root_resolved = root.resolve()
            matches: list[str] = []
            for item in root.rglob(pattern):
                if not self._is_within_root(item, root_resolved):
                    continue
                if not include_dirs and item.is_dir():
                    continue
                matches.append(str(item.relative_to(root)))
                if len(matches) >= max_results:
                    return matches, True
            return matches, False
        except PermissionError as exc:
            raise SandboxPermissionError(
                f"permission denied: {path}", path=path, operation="glob"
            ) from exc

    def grep(
        self,
        path: str,
        pattern: str,
        *,
        glob: str | None = None,
        literal: bool = False,
        case_sensitive: bool = False,
        max_results: int = 100,
    ) -> tuple[list[GrepMatch], bool]:
        try:
            root = Path(path)
            root_resolved = root.resolve()
            flags = 0 if case_sensitive else re.IGNORECASE
            if literal:
                regex = re.compile(re.escape(pattern), flags)
            else:
                # S10: ReDoS 防护——非 literal 模式校验 pattern
                _validate_regex_pattern(pattern)
                regex = re.compile(pattern, flags)
            matches: list[GrepMatch] = []
            for file_path in root.rglob(glob or "*"):
                if not self._is_within_root(file_path, root_resolved):
                    continue
                if file_path.is_dir():
                    continue
                if _is_path_ignored(file_path, root):
                    continue
                try:
                    stat = file_path.stat()
                except OSError:
                    continue
                if stat.st_size > DEFAULT_MAX_FILE_SIZE_BYTES:
                    continue
                try:
                    content = file_path.read_text(encoding="utf-8", errors="replace")
                except (PermissionError, OSError):
                    continue
                for line_num, line in enumerate(content.splitlines(), start=1):
                    if regex.search(line):
                        truncated = line[:DEFAULT_LINE_SUMMARY_LENGTH]
                        matches.append(
                            GrepMatch(str(file_path), line_num, truncated)
                        )
                        if len(matches) >= max_results:
                            return matches, True
            return matches, False
        except PermissionError as exc:
            raise SandboxPermissionError(
                f"permission denied: {path}", path=path, operation="grep"
            ) from exc

    def download_file(self, path: str) -> bytes:
        try:
            return Path(path).read_bytes()
        except FileNotFoundError as exc:
            raise SandboxFileNotFoundError(
                f"file not found: {path}", path=path, operation="download"
            ) from exc

    def update_file(self, path: str, content: bytes) -> None:
        try:
            p = Path(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(content)
        except PermissionError as exc:
            raise SandboxPermissionError(
                f"permission denied: {path}", path=path, operation="update"
            ) from exc

    def close(self) -> None:
        pass
