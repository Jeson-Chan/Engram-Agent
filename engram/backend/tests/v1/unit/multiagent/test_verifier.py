"""Unit tests for WorkspaceMergeVerifier and verify_subagent_outputs tool."""
from __future__ import annotations

import json
import posixpath

import pytest

from engram.backend.agents.multiagent.tools import set_current_state
from engram.backend.agents.multiagent.verifier import (
    WorkspaceMergeVerifier,
    make_verify_subagent_outputs_tool,
)
from engram.backend.agents.sandbox.exceptions import (
    SandboxCommandError,
    SandboxFileNotFoundError,
)


class _FakeSandbox:
    def __init__(
        self,
        files: dict[str, str],
        *,
        command_outputs: dict[str, str] | None = None,
        command_error: Exception | None = None,
    ) -> None:
        self.id = "sb-verify-1"
        self.files = dict(files)
        self.command_outputs = command_outputs or {}
        self.command_error = command_error
        self.commands_run: list[str] = []

    def list_dir(self, path: str, max_depth: int = 2, max_entries: int = 1000) -> list[str]:
        root = posixpath.normpath(path).rstrip("/")
        prefix = root + "/"
        children: set[str] = set()
        for fpath in self.files:
            if fpath.startswith(prefix):
                rest = fpath[len(prefix):]
                top = rest.split("/")[0]
                if top:
                    children.add(top)
        if not children and root not in ("/mnt/engram/user-data/workspace",):
            raise SandboxFileNotFoundError(f"dir not found: {path}", path=path, operation="list_dir")
        return sorted(children)

    def glob(
        self,
        path: str,
        pattern: str,
        *,
        include_dirs: bool = False,
        max_results: int = 200,
    ) -> tuple[list[str], bool]:
        root = posixpath.normpath(path).rstrip("/")
        prefix = root + "/"
        matches = sorted(fpath[len(prefix):] for fpath in self.files if fpath.startswith(prefix))
        return matches[:max_results], len(matches) > max_results

    def read_file(self, path: str) -> str:
        norm = posixpath.normpath(path)
        if norm not in self.files:
            raise SandboxFileNotFoundError(f"file not found: {path}", path=path, operation="read")
        return self.files[norm]

    def execute_command(self, command: str) -> str:
        self.commands_run.append(command)
        if self.command_error is not None:
            raise self.command_error
        for needle, out in self.command_outputs.items():
            if needle in command:
                return out
        return "__ENGRAM_VERIFY_OK__"


class _FakeProvider:
    def __init__(self, sandbox: _FakeSandbox | None) -> None:
        self._sandbox = sandbox

    def get(self, sandbox_id: str) -> _FakeSandbox | None:
        if self._sandbox is not None and self._sandbox.id == sandbox_id:
            return self._sandbox
        return None


def test_verifier_passes_with_non_conflicting_subagents_and_passing_tests():
    sb = _FakeSandbox(
        files={
            "/mnt/engram/user-data/workspace/mod_a.py": "def a():\n    return 1\n",
            "/mnt/engram/user-data/workspace/sub-1111/mod_a.py": "def a():\n    return 2\n",
            "/mnt/engram/user-data/workspace/sub-2222/mod_b.py": "def b():\n    return 3\n",
        },
        command_outputs={"pytest": "2 passed\n__ENGRAM_VERIFY_OK__"},
    )
    verifier = WorkspaceMergeVerifier(_FakeProvider(sb))
    res = verifier.verify(sandbox_id="sb-verify-1", test_command="pytest -q")

    assert res["passed"] is True
    assert res["subagents"] == ["sub-1111", "sub-2222"]
    assert res["conflicts"] == []
    assert len(res["diffs"]) == 2
    assert any("-    return 1" in d["diff"] and "+    return 2" in d["diff"] for d in res["diffs"])
    assert all(e["non_empty"] and not e["has_conflict_markers"] and e["syntax_ok"] for e in res["evidence"])
    assert res["tests"]["passed"] is True
    assert "2 passed" in res["tests"]["output"]


def test_verifier_detects_cross_subagent_conflicts():
    sb = _FakeSandbox(
        files={
            "/mnt/engram/user-data/workspace/sub-1111/app.py": "x = 1\n",
            "/mnt/engram/user-data/workspace/sub-2222/app.py": "x = 2\n",
        }
    )
    verifier = WorkspaceMergeVerifier(_FakeProvider(sb))
    res = verifier.verify(sandbox_id="sb-verify-1")

    assert res["passed"] is False
    assert len(res["conflicts"]) == 1
    conflict = res["conflicts"][0]
    assert conflict["path"] == "app.py"
    assert conflict["subagents"] == ["sub-1111", "sub-2222"]


def test_verifier_detects_python_syntax_error():
    sb = _FakeSandbox(
        files={
            "/mnt/engram/user-data/workspace/sub-1111/bad.py": "def broken(:\n    pass\n",
        }
    )
    verifier = WorkspaceMergeVerifier(_FakeProvider(sb))
    res = verifier.verify(sandbox_id="sb-verify-1")

    assert res["passed"] is False
    assert res["evidence"][0]["syntax_ok"] is False
    assert "syntax_error" in res["evidence"][0]


def test_verifier_detects_conflict_markers_and_empty_files():
    sb = _FakeSandbox(
        files={
            "/mnt/engram/user-data/workspace/sub-1111/note.md": "<<<<<<< HEAD\na\n=======\nb\n>>>>>>> x\n",
            "/mnt/engram/user-data/workspace/sub-2222/empty.py": "   \n",
        }
    )
    verifier = WorkspaceMergeVerifier(_FakeProvider(sb))
    res = verifier.verify(sandbox_id="sb-verify-1")

    assert res["passed"] is False
    by_path = {e["path"]: e for e in res["evidence"]}
    assert by_path["/mnt/engram/user-data/workspace/sub-1111/note.md"]["has_conflict_markers"] is True
    assert by_path["/mnt/engram/user-data/workspace/sub-2222/empty.py"]["non_empty"] is False


def test_verifier_reports_test_command_failure_and_redacts_secrets():
    sb = _FakeSandbox(
        files={
            "/mnt/engram/user-data/workspace/sub-1111/ok.py": "x = 1\n",
        },
        command_outputs={
            "pytest": "FAILED sk-abcdefghijklmnopqrstuvwxyz123456\n__ENGRAM_VERIFY_FAIL__"
        },
    )
    verifier = WorkspaceMergeVerifier(_FakeProvider(sb))
    res = verifier.verify(sandbox_id="sb-verify-1", test_command="pytest")

    assert res["passed"] is False
    assert res["tests"]["passed"] is False
    assert "sk-abcdefghijklmnopqrstuvwxyz123456" not in res["tests"]["output"]

    sb_err = _FakeSandbox(
        files={"/mnt/engram/user-data/workspace/sub-1111/ok.py": "x = 1\n"},
        command_error=SandboxCommandError("failed", command="pytest", exit_code=1),
    )
    res_err = WorkspaceMergeVerifier(_FakeProvider(sb_err)).verify(
        sandbox_id="sb-verify-1", test_command="pytest"
    )
    assert res_err["passed"] is False
    assert res_err["tests"]["passed"] is False


def test_verifier_missing_sandbox_returns_clean_failure():
    verifier = WorkspaceMergeVerifier(_FakeProvider(None))
    res = verifier.verify(sandbox_id=None)
    assert res["passed"] is False
    assert "error" in res

    res_missing = verifier.verify(sandbox_id="unknown-sb")
    assert res_missing["passed"] is False
    assert "sandbox not found" in res_missing["error"]


@pytest.mark.asyncio
async def test_verify_subagent_outputs_tool_sync_and_async():
    sb = _FakeSandbox(
        files={
            "/mnt/engram/user-data/workspace/sub-a/lib.py": "def ok():\n    return True\n",
        },
        command_outputs={"pytest": "1 passed\n__ENGRAM_VERIFY_OK__"},
    )
    tool = make_verify_subagent_outputs_tool(_FakeProvider(sb))
    assert tool.name == "verify_subagent_outputs"

    set_current_state({"sandbox": {"sandbox_id": "sb-verify-1"}})
    try:
        sync_raw = tool.invoke({"subagent_ids": ["sub-a"], "test_command": "pytest"})
        sync_data = json.loads(sync_raw)
        assert sync_data["passed"] is True
        assert sync_data["subagents"] == ["sub-a"]

        async_raw = await tool.ainvoke({"subagent_ids": ["sub-a"], "test_command": "pytest"})
        async_data = json.loads(async_raw)
        assert async_data["passed"] is True
    finally:
        set_current_state({})
