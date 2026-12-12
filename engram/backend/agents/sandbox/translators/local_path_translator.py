from __future__ import annotations

import re
from functools import cached_property
from pathlib import Path, PurePosixPath

from engram.backend.agents.sandbox.types import PathMapping, ResolvedPath

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_WINDOWS_ABS_DRIVE_RE = re.compile(r"^[A-Za-z]:[/\\]")


class LocalPathTranslator:
    """LocalPathTranslator — PathMapping 翻译 + cached_property 三套正则 + 反向脱敏。

    方案 C 三组件之一。Local 用 PathMapping 翻译虚拟→物理；
    Docker/E2B 用 IdentityTranslator 直传。

    INVARIANT:
    - translate_path 幂等：同一虚拟路径多次翻译结果一致
    - mask_output 是 translate_path 逆操作：物理路径 → 虚拟路径
    - 按 container_path 长度降序匹配（防 /mnt/engram/skills 误匹配 /mnt/engram/skills-extra）
    - 路径穿越拒：POSIX/Windows 穿越（..、..\\、UNC）及 resolve() 跟随 symlink 后越界检测
    - allow_host_paths=True（dev 模式）放行原生宿主机绝对路径与 ~ 展开
    """

    def __init__(
        self,
        path_mappings: list[PathMapping],
        *,
        allow_host_paths: bool = False,
    ) -> None:
        self._mappings = path_mappings
        self._allow_host_paths = allow_host_paths

    @cached_property
    def _mappings_by_container_specificity(self) -> list[PathMapping]:
        """按 container_path 长度降序（前向解析用）。"""
        return sorted(self._mappings, key=lambda m: len(m.container_path), reverse=True)

    @cached_property
    def _mappings_by_local_specificity(self) -> list[PathMapping]:
        """按 local_path 长度降序（反向解析用）。"""
        return sorted(self._mappings, key=lambda m: len(m.local_path), reverse=True)

    @cached_property
    def _resolved_local_paths(self) -> dict[PathMapping, str]:
        """每个 mapping 的 resolve() 后物理路径（避免重复 syscall）。"""
        return {m: str(Path(m.local_path).resolve()) for m in self._mappings}

    @cached_property
    def _command_pattern(self) -> re.Pattern[str] | None:
        """bash 命令里容器路径的匹配器（shell-aware 边界）。"""
        patterns = [
            re.escape(m.container_path) + r"(?=/|$|[\s\"';&|<>():,\]\}])"
            for m in self._mappings_by_container_specificity
        ]
        return re.compile("|".join(f"({p})" for p in patterns)) if patterns else None

    @cached_property
    def _reverse_output_patterns(self) -> list[tuple[re.Pattern[str], PathMapping, str]]:
        """物理路径 → 虚拟路径的反向匹配（输出脱敏用），按 local_path 长度降序。

        返回 (pattern, mapping, local) 三元组：同时兼容 Windows 反斜杠、正斜杠与 MSYS `/d/...`。
        """
        result: list[tuple[re.Pattern[str], PathMapping, str]] = []
        for m in self._mappings_by_local_specificity:
            local = self._resolved_local_paths[m]
            variants = [local]
            fwd = local.replace("\\", "/")
            if fwd != local:
                variants.append(fwd)
            if len(fwd) >= 3 and fwd[1] == ":" and fwd[2] == "/":
                msys = f"/{fwd[0].lower()}/{fwd[3:]}"
                variants.append(msys)
            for v in variants:
                escaped = re.escape(v)
                path_re = re.compile(escaped + r"(?:[\\/][^\\/\s\"';&|<>()]*)*")
                result.append((path_re, m, v))
        return result

    @staticmethod
    def _is_host_absolute_path(path: str) -> bool:
        return bool(
            _WINDOWS_ABS_DRIVE_RE.match(path)
            or path == "~"
            or path.startswith(("~/", "~\\"))
            or path.startswith("/")
        )

    def _reject_unsafe_virtual_path(self, virtual_path: str) -> None:
        if "\x00" in virtual_path:
            raise PermissionError(f"path traversal detected (null byte): {virtual_path!r}")
        if (
            ".." in PurePosixPath(virtual_path).parts
            or ".." in virtual_path.replace("\\", "/").split("/")
        ):
            raise PermissionError(f"path traversal detected: {virtual_path}")
        if virtual_path.startswith(("\\\\", "//")):
            raise PermissionError(f"path traversal detected (UNC): {virtual_path}")
        if self._allow_host_paths and self._is_host_absolute_path(virtual_path):
            return
        if _WINDOWS_DRIVE_RE.match(virtual_path):
            raise PermissionError(f"path traversal detected (unmapped drive/UNC): {virtual_path}")
        if "\\" in virtual_path:
            raise PermissionError(
                f"path traversal detected (backslash separator): {virtual_path}"
            )

    def _resolve_path_with_mapping(self, virtual_path: str) -> ResolvedPath:
        """虚拟路径 → ResolvedPath（含物理路径 + 匹配的 mapping）。"""
        self._reject_unsafe_virtual_path(virtual_path)
        for mapping in self._mappings_by_container_specificity:
            container_path = mapping.container_path.rstrip("/")
            if virtual_path == container_path or virtual_path.startswith(
                container_path + "/"
            ):
                relative = virtual_path[len(container_path):].lstrip("/")
                local_root = Path(self._resolved_local_paths[mapping])
                candidate = (local_root / relative) if relative else local_root
                try:
                    resolved = candidate.resolve()
                except (OSError, RuntimeError) as exc:
                    raise PermissionError(
                        f"path traversal detected: {virtual_path}"
                    ) from exc
                if not resolved.is_relative_to(local_root):
                    raise PermissionError(
                        f"path traversal detected: {virtual_path}"
                    )
                return ResolvedPath(str(resolved), mapping)
        if self._allow_host_paths and self._is_host_absolute_path(virtual_path):
            try:
                resolved_host = Path(virtual_path).expanduser().resolve()
            except (OSError, RuntimeError) as exc:
                raise PermissionError(f"invalid host path: {virtual_path}") from exc
            return ResolvedPath(str(resolved_host), None)
        return ResolvedPath(virtual_path, None)

    def translate_path(self, virtual_path: str) -> str:
        return self._resolve_path_with_mapping(virtual_path).path

    def to_host(self, virtual_path: str) -> str:
        """Alias for translate_path (virtual path → validated host path)."""
        return self.translate_path(virtual_path)

    def translate_command(self, command: str) -> str:
        if self._command_pattern is None:
            return command

        def _repl(match: re.Match[str]) -> str:
            translated = self.translate_path(match.group(0))
            if "\\" in translated and _WINDOWS_DRIVE_RE.match(translated):
                translated = translated.replace("\\", "/")
            if any(ch.isspace() for ch in translated):
                # Avoid double-quoting if match already sits inside quotes
                start = match.start()
                if start > 0 and command[start - 1] in ("'", '"'):
                    return translated
                escaped = translated.replace('"', '\\"')
                return f'"{escaped}"'
            return translated

        return self._command_pattern.sub(_repl, command)

    def mask_output(self, output: str) -> str:
        """物理路径 → 虚拟路径（脱敏）。

        匹配 local_root + 子路径，替换为 container + 子路径（\\ 转 /）。
        """
        result = output
        for path_re, mapping, local in self._reverse_output_patterns:
            container = mapping.container_path

            def replace_match(match: re.Match[str], container=container, local=local) -> str:
                matched = match.group(0)
                relative = matched[len(local):].replace("\\", "/")
                return f"{container}{relative}"

            result = path_re.sub(replace_match, result)
        return result
