"""Unit tests for update_env_file escaping and Gateway GET / PUT /config hot-reload."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from dotenv import dotenv_values
from fastapi.testclient import TestClient

from engram.backend.app.cli.setup_wizard import update_env_file
from engram.backend.app.gateway.main import create_app


def test_update_env_file_quotes_special_chars_and_preserves_export(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# comment line\n"
        "export DEEPSEEK_API_KEY=old-key\n"
        "KEEP_ME=unchanged\n",
        encoding="utf-8",
    )

    update_env_file(
        env_file,
        {
            "DEEPSEEK_API_KEY": "sk-abc#123",
            "ENGRAM_SANDBOX_WORKSPACE_MOUNT": r"C:\Users\My Name\Repo",
            "ENGRAM_SANDBOX_ALLOWED_COMMANDS": "docker,kubectl",
        },
        create=True,
    )

    parsed = dotenv_values(env_file)
    assert parsed["DEEPSEEK_API_KEY"] == "sk-abc#123"
    assert parsed["ENGRAM_SANDBOX_WORKSPACE_MOUNT"] == r"C:\Users\My Name\Repo"
    assert parsed["ENGRAM_SANDBOX_ALLOWED_COMMANDS"] == "docker,kubectl"
    assert parsed["KEEP_ME"] == "unchanged"
    # Verify export line was replaced cleanly without leaving duplicate keys
    text = env_file.read_text(encoding="utf-8")
    assert text.count("DEEPSEEK_API_KEY=") == 1


def test_gateway_config_get_put_validation_and_hot_reload(
    tmp_path: Path, in_memory_gateway_stores: dict[str, Any]
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "DEEPSEEK_API_KEY=sk-secret-value\n"
        "ENGRAM_SANDBOX_LOCAL_PROFILE=dev\n",
        encoding="utf-8",
    )

    reloaded_calls: list[dict[str, str]] = []

    class _FakeRuntime:
        def reload_from_env(self, updates: dict[str, str]) -> tuple[Any, dict[str, Any]]:
            reloaded_calls.append(dict(updates))
            restart_keys = [k for k in updates if k == "ENGRAM_REDIS_URL"]
            reloaded = [k for k in updates if k not in restart_keys]
            return self, {
                "reloaded": reloaded,
                "restart_required": bool(restart_keys),
                "restart_required_keys": restart_keys,
            }

    app = create_app(runtime_factory=lambda: None, **in_memory_gateway_stores)
    app.state.env_path = env_file

    with TestClient(app) as client:
        app.state.runtime = _FakeRuntime()

        get_resp = client.get("/config")
        assert get_resp.status_code == 200
        data = get_resp.json()
        assert data["values"]["ENGRAM_SANDBOX_LOCAL_PROFILE"] == "dev"
        assert "DEEPSEEK_API_KEY" not in data["values"]
        assert "DEEPSEEK_API_KEY" in data["configured_secrets"]
        assert "sk-secret-value" not in get_resp.text

        # Invalid int -> 400
        bad_int = client.put("/config", json={"updates": {"ENGRAM_MEMORY_PHASE2_TURNS": "abc"}})
        assert bad_int.status_code == 400

        # Invalid profile -> 400
        bad_prof = client.put("/config", json={"updates": {"ENGRAM_SANDBOX_LOCAL_PROFILE": "strict"}})
        assert bad_prof.status_code == 400

        # Valid update including hot-reload + restart_required key
        put_resp = client.put(
            "/config",
            json={
                "updates": {
                    "ENGRAM_SANDBOX_ALLOWED_COMMANDS": "docker,kubectl",
                    "ENGRAM_SANDBOX_BLOCKED_COMMANDS": "rm,curl",
                    "ENGRAM_REDIS_URL": "redis://localhost:6380/0",
                }
            },
        )
        assert put_resp.status_code == 200
        body = put_resp.json()
        assert body["ok"] is True
        assert body["restart_required"] is True
        assert body["restart_required_keys"] == ["ENGRAM_REDIS_URL"]
        assert len(reloaded_calls) == 1
        assert reloaded_calls[0]["ENGRAM_SANDBOX_ALLOWED_COMMANDS"] == "docker,kubectl"

    written = dotenv_values(env_file)
    assert written["ENGRAM_SANDBOX_ALLOWED_COMMANDS"] == "docker,kubectl"
    assert written["ENGRAM_SANDBOX_BLOCKED_COMMANDS"] == "rm,curl"
    assert written["ENGRAM_REDIS_URL"] == "redis://localhost:6380/0"
