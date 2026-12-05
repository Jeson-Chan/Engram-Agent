"""Deliberate violations of TP001-TP008 for lint/test_project_rules.py.

Line numbers are asserted directly by lint/test_project_rules.py.
"""

import os
import subprocess
import httpx
import redis
import uvicorn


def bad_env() -> str:
    return os.environ.get("SECRET_KEY", "")


def bad_print(msg: str) -> None:
    print(msg)


def bad_shell(cmd: str) -> None:
    subprocess.Popen(cmd, shell=True)


def bad_silent_except() -> list[str]:
    try:
        return [str(httpx), str(redis)]
    except Exception:
        pass
    try:
        return []
    except Exception:
        return []


def bad_excuse() -> int:
    # temporary fix until upstream changes
    return 1


def bad_bind(app: object) -> None:
    uvicorn.run(app, host="0.0.0.0", port=8000)
