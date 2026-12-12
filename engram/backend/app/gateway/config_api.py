"""Gateway configuration read/write & live hot-reload endpoints (GET / PUT /config)."""

from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path
from typing import Any

from dotenv import dotenv_values
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from engram.backend.app.cli.setup_wizard import update_env_file

_PROJECT_ROOT = Path(__file__).resolve().parents[4]
_ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]+$")
_SECRET_KEY_RE = re.compile(r"(?:_API_KEY|_TOKEN|_SECRET|_PASSWORD|_DSN|_REDIS_URL)$", re.IGNORECASE)
_POSITIVE_INT_KEYS = frozenset({
    "ENGRAM_MEMORY_PHASE2_TURNS",
    "ENGRAM_MULTIAGENT_MAX_CONCURRENT",
    "ENGRAM_MEMORY_TTL_SECONDS",
    "ENGRAM_MEMORY_HOT_MAX_ENTRIES",
    "ENGRAM_MEMORY_TOKEN_BUDGET",
    "ENGRAM_SANDBOX_IDLE_TIMEOUT",
    "ENGRAM_SANDBOX_REPLICAS",
})


class ConfigUpdateRequest(BaseModel):
    updates: dict[str, str] = Field(default_factory=dict)


def _resolve_env_path(app: FastAPI) -> Path:
    configured = getattr(app.state, "env_path", None)
    if isinstance(configured, Path):
        return configured
    if isinstance(configured, str) and configured.strip():
        return Path(configured)
    return _PROJECT_ROOT / ".env"


def _is_secret_key(key: str) -> bool:
    return bool(_SECRET_KEY_RE.search(key) or key in {"ENGRAM_REDIS_URL"})


def _validate_updates(updates: dict[str, str]) -> dict[str, str]:
    normalized: dict[str, str] = {}
    for raw_key, raw_val in updates.items():
        key = str(raw_key).strip()
        if not _ENV_KEY_RE.match(key):
            raise HTTPException(status_code=400, detail=f"invalid config key: {raw_key}")
        val = "" if raw_val is None else str(raw_val).strip()
        if key in _POSITIVE_INT_KEYS and val != "":
            try:
                parsed = int(val)
                if parsed < 1:
                    raise ValueError("must be >= 1")
            except ValueError as exc:
                raise HTTPException(
                    status_code=400,
                    detail=f"{key} must be a positive integer (got {val!r})",
                ) from exc
        if key == "ENGRAM_SANDBOX_LOCAL_PROFILE" and val not in ("", "dev", "container"):
            raise HTTPException(
                status_code=400,
                detail=f"ENGRAM_SANDBOX_LOCAL_PROFILE must be 'dev' or 'container' (got {val!r})",
            )
        normalized[key] = val
    return normalized


def mount_config_routes(app: FastAPI) -> None:
    """Mount Gateway config inspection and hot-reload persistence endpoints."""

    @app.get("/config")
    def get_config() -> dict[str, Any]:
        env_path = _resolve_env_path(app)
        file_vals: dict[str, str] = {}
        if env_path.is_file():
            try:
                file_vals = {
                    k: (v or "")
                    for k, v in dotenv_values(env_path).items()
                    if isinstance(k, str)
                }
            except Exception:
                file_vals = {}

        values: dict[str, str] = {}
        configured_secrets: list[str] = []
        all_keys = sorted(set(file_vals.keys()))
        for key in all_keys:
            val = (file_vals.get(key) or "").strip()
            if _is_secret_key(key):
                if val or os.environ.get(key, "").strip():
                    configured_secrets.append(key)
            else:
                values[key] = val

        for env_key in sorted(os.environ.keys()):
            if _is_secret_key(env_key) and env_key not in configured_secrets:
                if os.environ.get(env_key, "").strip():
                    configured_secrets.append(env_key)

        return {
            "env_path": str(env_path),
            "values": values,
            "configured_secrets": sorted(set(configured_secrets)),
        }

    @app.put("/config")
    async def put_config(payload: ConfigUpdateRequest) -> dict[str, Any]:
        updates = _validate_updates(payload.updates)
        env_path = _resolve_env_path(app)

        if not updates:
            return {
                "ok": True,
                "saved_keys": [],
                "reloaded": [],
                "restart_required": False,
                "restart_required_keys": [],
            }

        try:
            await asyncio.to_thread(update_env_file, env_path, updates, create=True)
        except OSError as exc:
            raise HTTPException(
                status_code=500,
                detail=f"failed to write config file {env_path}: {exc}",
            ) from exc

        reloaded: list[str] = []
        restart_required_keys: list[str] = []
        if "ENGRAM_LOCALE" in updates:
            from engram.backend.app.i18n import set_locale

            set_locale(updates["ENGRAM_LOCALE"] or "zh")
        runtime = getattr(app.state, "runtime", None)
        if runtime is not None and hasattr(runtime, "reload_from_env"):
            new_runtime, info = await asyncio.to_thread(runtime.reload_from_env, updates)
            app.state.runtime = new_runtime
            reloaded = list(info.get("reloaded") or [])
            restart_required_keys = list(info.get("restart_required_keys") or [])

        return {
            "ok": True,
            "saved_keys": sorted(updates.keys()),
            "reloaded": reloaded,
            "restart_required": bool(restart_required_keys),
            "restart_required_keys": restart_required_keys,
        }
