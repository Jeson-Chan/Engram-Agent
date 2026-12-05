"""Compliant fixture: must produce zero TP001-TP008 violations."""

from __future__ import annotations

import logging
import subprocess
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class GatewaySettings:
    host: str = "127.0.0.1"
    port: int = 8765


def safe_subprocess(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, shell=False, capture_output=True, text=True, check=True)


def safe_handler(fetch_fn) -> list[str]:
    try:
        return list(fetch_fn())
    except RuntimeError:
        logger.exception("backend unavailable")
        raise
