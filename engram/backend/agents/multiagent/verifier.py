"""WorkspaceMergeVerifier & verify_subagent_outputs — Lead-only merge verification.

Discovers per-subagent isolated workspaces (``<target_root>/sub-*``), checks
for overlapping conflicting edits across subagents, computes bounded unified
diffs against the workspace root, validates non-emptiness / conflict markers /
Python syntax, and optionally executes a verification test command in sandbox.
"""
from __future__ import annotations

import asyncio
import contextvars
import difflib
import json
import posixpath
from typing import Any

from langchain_core.tools import BaseTool, StructuredTool

from engram.backend.agents.multiagent.redaction import redact_secrets
from engram.backend.agents.multiagent.tools import (
    _extract_sandbox_id,
    get_current_state,
)
from engram.backend.agents.sandbox.exceptions import SandboxCommandError, SandboxError
from engram.backend.agents.sandbox.integration.context import get_sandbox_id

_MAX_DIFF_LINES = 80
_MAX_TOTAL_DIFF_CHARS = 12000
_MAX_TEST_OUTPUT_CHARS = 4000
_OK_SENTINEL = "__ENGRAM_VERIFY_OK__"
_FAIL_SENTINEL = "__ENGRAM_VERIFY_FAIL__"


def _normalize_posix(path: str) -> str:
    norm = posixpath.normpath((path or "/").replace("\\", "/"))
    return norm if norm == "/" else norm.rstrip("/")


class WorkspaceMergeVerifier:
    """Inspect and verify coding outputs written under per-subagent workspaces."""

    def __init__(self, sandbox_provider: Any) -> None:
        self._sandbox_provider = sandbox_provider

    def _discover_subagents(
        self,
        sandbox: Any,
        root: str,
        subagent_ids: list[str] | None,
    ) -> list[str]:
        try:
            entries = sandbox.list_dir(root, max_depth=1)
        except SandboxError:
            entries = []

        discovered: list[str] = []
        seen: set[str] = set()
        prefix = "" if root == "/" else root + "/"
        for entry in entries or []:
            norm = str(entry).replace("\\", "/").rstrip("/")
            if not norm or norm == root:
                continue
            rel = norm[len(prefix):] if prefix and norm.startswith(prefix) else norm.lstrip("/")
            top = rel.split("/")[0]
            if top.startswith("sub-") and top not in seen:
                seen.add(top)
                discovered.append(top)

        if subagent_ids is not None:
            wanted = {str(s).strip() for s in subagent_ids if str(s).strip()}
            discovered = [s for s in discovered if s in wanted]
        return discovered

    def _list_subagent_files(self, sandbox: Any, sub_dir: str) -> list[tuple[str, str]]:
        try:
            items, _ = sandbox.glob(sub_dir, "**/*", include_dirs=False)
        except (AttributeError, NotImplementedError, SandboxError):
            try:
                items = sandbox.list_dir(sub_dir, max_depth=10)
            except SandboxError:
                items = []

        results: list[tuple[str, str]] = []
        prefix = sub_dir + "/"
        for item in items or []:
            norm = str(item).replace("\\", "/").rstrip("/")
            if not norm or norm == sub_dir:
                continue
            rel = norm[len(prefix):] if norm.startswith(prefix) else norm.lstrip("/")
            if not rel:
                continue
            results.append((rel, f"{sub_dir}/{rel}"))
        return results

    def verify(
        self,
        *,
        sandbox_id: str | None,
        subagent_ids: list[str] | None = None,
        test_command: str | None = None,
        target_root: str = "/mnt/engram/user-data/workspace",
    ) -> dict[str, Any]:
        root = _normalize_posix(target_root or "/mnt/engram/user-data/workspace")
        if not sandbox_id or self._sandbox_provider is None:
            return {
                "passed": False,
                "error": "sandbox_id is not available for verification",
                "target_root": redact_secrets(root),
                "subagents": [],
                "conflicts": [],
                "diffs": [],
                "evidence": [],
            }

        try:
            sandbox = self._sandbox_provider.get(sandbox_id)
        except Exception as exc:
            return {
                "passed": False,
                "error": redact_secrets(str(exc)),
                "target_root": redact_secrets(root),
                "subagents": [],
                "conflicts": [],
                "diffs": [],
                "evidence": [],
            }

        if sandbox is None:
            return {
                "passed": False,
                "error": redact_secrets(f"sandbox not found: {sandbox_id}"),
                "target_root": redact_secrets(root),
                "subagents": [],
                "conflicts": [],
                "diffs": [],
                "evidence": [],
            }

        discovered = self._discover_subagents(sandbox, root, subagent_ids)
        files_by_rel: dict[str, list[tuple[str, str]]] = {}
        diffs: list[dict[str, str]] = []
        evidence: list[dict[str, Any]] = []
        total_diff_chars = 0

        for sub_id in discovered:
            sub_dir = f"{root}/{sub_id}"
            for rel, full_path in self._list_subagent_files(sandbox, sub_dir):
                try:
                    text = sandbox.read_file(full_path)
                except Exception as exc:
                    evidence.append({
                        "subagent": sub_id,
                        "path": redact_secrets(full_path),
                        "non_empty": False,
                        "has_conflict_markers": False,
                        "syntax_ok": False,
                        "error": redact_secrets(str(exc)),
                    })
                    continue

                files_by_rel.setdefault(rel, []).append((sub_id, text))

                target_file = f"{root}/{rel}"
                try:
                    base_text = sandbox.read_file(target_file)
                except Exception:
                    base_text = ""

                diff_lines = list(
                    difflib.unified_diff(
                        base_text.splitlines(),
                        text.splitlines(),
                        fromfile=target_file,
                        tofile=full_path,
                        lineterm="",
                    )
                )
                if len(diff_lines) > _MAX_DIFF_LINES:
                    diff_lines = [*diff_lines[:_MAX_DIFF_LINES], "... (truncated)"]
                diff_text = redact_secrets("\n".join(diff_lines))
                if diff_text and total_diff_chars < _MAX_TOTAL_DIFF_CHARS:
                    remaining_chars = _MAX_TOTAL_DIFF_CHARS - total_diff_chars
                    if len(diff_text) > remaining_chars:
                        diff_text = diff_text[:remaining_chars] + "\n... (truncated)"
                    total_diff_chars += len(diff_text)
                    diffs.append({
                        "subagent": sub_id,
                        "path": redact_secrets(rel),
                        "diff": diff_text,
                    })

                ev_entry: dict[str, Any] = {
                    "subagent": sub_id,
                    "path": redact_secrets(full_path),
                    "non_empty": bool(text.strip()),
                    "has_conflict_markers": ("<<<<<<<" in text or ">>>>>>>" in text),
                    "syntax_ok": True,
                }
                if full_path.endswith(".py"):
                    try:
                        compile(text, full_path, "exec")
                    except SyntaxError as exc:
                        ev_entry["syntax_ok"] = False
                        ev_entry["syntax_error"] = redact_secrets(
                            f"line {exc.lineno}: {exc.msg}"
                        )
                evidence.append(ev_entry)

        conflicts: list[dict[str, Any]] = []
        for rel, entries in files_by_rel.items():
            if len(entries) >= 2 and len({content for _, content in entries}) > 1:
                conflicts.append({
                    "path": redact_secrets(rel),
                    "subagents": [sub for sub, _ in entries],
                    "reason": "differing content across subagents",
                })

        has_test_cmd = bool(test_command and test_command.strip())
        test_passed = True
        test_output = ""
        if has_test_cmd:
            assert test_command is not None
            clean_cmd = test_command.strip()
            wrapped_cmd = (
                f"{clean_cmd} && echo {_OK_SENTINEL} || echo {_FAIL_SENTINEL}"
            )
            try:
                raw_out = sandbox.execute_command(wrapped_cmd)
                test_passed = (
                    _OK_SENTINEL in raw_out and _FAIL_SENTINEL not in raw_out
                )
                cleaned = (
                    raw_out.replace(_OK_SENTINEL, "")
                    .replace(_FAIL_SENTINEL, "")
                    .strip()
                )
                if len(cleaned) > _MAX_TEST_OUTPUT_CHARS:
                    cleaned = cleaned[:_MAX_TEST_OUTPUT_CHARS] + "\n... (truncated)"
                test_output = redact_secrets(cleaned)
            except (SandboxCommandError, SandboxError) as exc:
                test_passed = False
                test_output = redact_secrets(str(exc))

        subagents_ok = True if subagent_ids is None else bool(discovered)
        evidence_ok = all(
            e["non_empty"]
            and not e["has_conflict_markers"]
            and e.get("syntax_ok", True)
            for e in evidence
        )
        passed = subagents_ok and (not conflicts) and evidence_ok and test_passed

        result: dict[str, Any] = {
            "passed": passed,
            "target_root": redact_secrets(root),
            "subagents": discovered,
            "conflicts": conflicts,
            "diffs": diffs,
            "evidence": evidence,
        }
        if has_test_cmd:
            assert test_command is not None
            result["tests"] = {
                "command": redact_secrets(test_command.strip()),
                "passed": test_passed,
                "output": test_output,
            }
        return result


def make_verify_subagent_outputs_tool(sandbox_provider: Any) -> BaseTool:
    """Create the Lead-only ``verify_subagent_outputs`` verification tool."""
    verifier = WorkspaceMergeVerifier(sandbox_provider)

    def _sync_verify(
        subagent_ids: list[str] | None = None,
        test_command: str | None = None,
        target_root: str = "/mnt/engram/user-data/workspace",
    ) -> str:
        sandbox_id = _extract_sandbox_id(get_current_state(), None) or get_sandbox_id()
        result = verifier.verify(
            sandbox_id=sandbox_id,
            subagent_ids=subagent_ids,
            test_command=test_command,
            target_root=target_root,
        )
        return json.dumps(result, ensure_ascii=False)

    async def _async_verify(
        subagent_ids: list[str] | None = None,
        test_command: str | None = None,
        target_root: str = "/mnt/engram/user-data/workspace",
    ) -> str:
        ctx = contextvars.copy_context()
        return await asyncio.to_thread(
            ctx.run,
            _sync_verify,
            subagent_ids=subagent_ids,
            test_command=test_command,
            target_root=target_root,
        )

    return StructuredTool.from_function(
        func=_sync_verify,
        coroutine=_async_verify,
        name="verify_subagent_outputs",
        description=(
            "Inspect isolated subagent workspaces (sub-*), detect cross-subagent file "
            "conflicts, compute diffs against workspace root, verify syntax/non-empty "
            "artifacts, and optionally run a test_command before merging."
        ),
    )
