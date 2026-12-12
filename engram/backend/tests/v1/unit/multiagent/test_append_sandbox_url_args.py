from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

from engram.backend.agents.multiagent.runtimes import append_sandbox_url_args
from engram.backend.agents.sandbox.local.local_sandbox_provider import (
    LocalSandboxProvider,
)
from engram.backend.agents.sandbox.types import PathMapping


class TestAppendSandboxUrlArgs:
    def test_none_provider_no_append(self) -> None:
        cmd: list[str] = []
        append_sandbox_url_args(cmd, None, "abc")
        assert cmd == []

    def test_docker_provider_appends_url_and_root(self) -> None:
        provider = MagicMock()
        info = MagicMock()
        info.sandbox_url = "http://localhost:8080"
        provider.get_sandbox_info.return_value = info
        provider._sandbox_root = "/data/aio_docker"

        cmd: list[str] = []
        append_sandbox_url_args(cmd, provider, "abc")

        assert "--sandbox-url" in cmd
        assert "http://localhost:8080" in cmd
        assert "--sandbox-root" in cmd
        assert "/data/aio_docker" in cmd

    def test_local_provider_returns_none_no_append(self) -> None:
        provider = MagicMock()
        provider.get_sandbox_info.return_value = None

        cmd: list[str] = []
        append_sandbox_url_args(cmd, provider, "abc")

        assert cmd == []

    def test_empty_sandbox_url_no_append(self) -> None:
        provider = MagicMock()
        info = MagicMock()
        info.sandbox_url = ""
        provider.get_sandbox_info.return_value = info

        cmd: list[str] = []
        append_sandbox_url_args(cmd, provider, "abc")

        assert cmd == []

    def test_no_sandbox_root_attr_only_url(self) -> None:
        provider = MagicMock()
        info = MagicMock()
        info.sandbox_url = "http://localhost:8080"
        provider.get_sandbox_info.return_value = info
        del provider._sandbox_root

        cmd: list[str] = []
        append_sandbox_url_args(cmd, provider, "abc")

        assert "--sandbox-url" in cmd
        assert "http://localhost:8080" in cmd
        assert "--sandbox-root" not in cmd

    def test_real_local_provider_appends_path_mappings_json(self, tmp_path: Path) -> None:
        provider = LocalSandboxProvider(
            path_mappings=[
                PathMapping("/mnt/engram/user-data/workspace", str(tmp_path)),
                PathMapping("/mnt/engram/skills", str(tmp_path / "skills"), read_only=True),
            ]
        )

        cmd: list[str] = []
        append_sandbox_url_args(cmd, provider, "abc")

        assert len(cmd) == 2
        assert cmd[0] == "--path-mappings-json"
        decoded = json.loads(cmd[1])
        assert decoded == [
            {
                "container_path": "/mnt/engram/user-data/workspace",
                "local_path": str(tmp_path),
                "read_only": False,
            },
            {
                "container_path": "/mnt/engram/skills",
                "local_path": str(tmp_path / "skills"),
                "read_only": True,
            },
        ]

    def test_empty_real_local_provider_no_append(self) -> None:
        provider = LocalSandboxProvider()

        cmd: list[str] = []
        append_sandbox_url_args(cmd, provider, "abc")

        assert cmd == []
