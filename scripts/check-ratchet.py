"""Ratchet runner for ruff and mypy against quality/rule-baselines.json.

Ensures:
- Zero errors in any new file not present in the baseline.
- Error count in any legacy file never exceeds its recorded baseline.
- Supports --update-baseline to snapshot current clean/ratcheted counts during setup or cleanup.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MYPY_TARGETS = [
    "lint",
    "engram/backend/app/gateway",
    "engram/backend/agents/memory/adapters",
    "engram/backend/agents/sandbox/guards",
    "engram/backend/agents/mcp/guards",
]
MYPY_LINE_RE = re.compile(r"^([^:\r\n]+):(\d+)(?::\d+)?:\s+error:\s+(.*)$")


def _norm_rel(path_str: str) -> str:
    p = Path(path_str)
    if p.is_absolute():
        try:
            return p.resolve().relative_to(ROOT.resolve()).as_posix()
        except ValueError:
            return p.as_posix()
    return path_str.replace("\\", "/").lstrip("./")


def _run_ruff() -> tuple[dict[str, list[str]], dict[str, int]]:
    proc = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--output-format", "json", "engram/backend", "lint"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    items = json.loads(proc.stdout or "[]")
    by_file: dict[str, list[str]] = {}
    counts: Counter[str] = Counter()
    for item in items:
        rel = _norm_rel(item["filename"])
        line = item["location"]["row"]
        code = item["code"]
        msg = item["message"]
        by_file.setdefault(rel, []).append(f"{rel}:{line}: {code} {msg}")
        counts[rel] += 1
    return by_file, dict(sorted(counts.items()))


def _run_mypy() -> tuple[dict[str, list[str]], dict[str, int]]:
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "mypy",
            "--no-error-summary",
            "--show-error-codes",
            *MYPY_TARGETS,
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    by_file: dict[str, list[str]] = {}
    counts: Counter[str] = Counter()
    for raw in (proc.stdout + "\n" + proc.stderr).splitlines():
        m = MYPY_LINE_RE.match(raw.strip())
        if not m:
            continue
        rel = _norm_rel(m.group(1))
        line = m.group(2)
        msg = m.group(3)
        by_file.setdefault(rel, []).append(f"{rel}:{line}: mypy {msg}")
        counts[rel] += 1
    return by_file, dict(sorted(counts.items()))


def _check_against_baseline(
    tool_name: str,
    by_file: dict[str, list[str]],
    counts: dict[str, int],
    baseline: dict[str, int],
) -> int:
    failed = 0
    for rel, count in sorted(counts.items()):
        allowed = int(baseline.get(rel, 0))
        if count > allowed:
            failed = 1
            sys.stdout.write(
                f"{tool_name} ratchet exceeded in {rel}: {count} errors > baseline {allowed}\n"
            )
            for line in by_file.get(rel, [])[:20]:
                sys.stdout.write(f"  {line}\n")
    return failed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Trust Pyramid ratchet checker for ruff & mypy")
    parser.add_argument("tool", choices=["ruff", "mypy", "update-all"])
    parser.add_argument(
        "--baseline",
        type=Path,
        default=ROOT / "quality" / "rule-baselines.json",
    )
    args = parser.parse_args(argv)

    if args.tool == "update-all":
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from lint.project_rules import build_baseline, check_paths

        _, ruff_counts = _run_ruff()
        _, mypy_counts = _run_mypy()
        pr_violations = check_paths([ROOT / "engram" / "backend"], ROOT)
        pr_counts = build_baseline(pr_violations)
        payload = {
            "_note": "Ratchet baselines (per-file max allowed violations). Counts may only go down; new files must have 0.",
            "project_rules": pr_counts,
            "ruff": ruff_counts,
            "mypy": mypy_counts,
        }
        args.baseline.parent.mkdir(parents=True, exist_ok=True)
        args.baseline.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        sys.stdout.write(
            f"Updated {args.baseline}: "
            f"project_rules={sum(sum(v.values()) for v in pr_counts.values())}, "
            f"ruff={sum(ruff_counts.values())}, "
            f"mypy={sum(mypy_counts.values())}\n"
        )
        return 0

    if not args.baseline.is_file():
        sys.stderr.write(f"missing baseline file: {args.baseline}\n")
        return 1
    data = json.loads(args.baseline.read_text(encoding="utf-8"))
    if args.tool == "ruff":
        by_file, counts = _run_ruff()
        return _check_against_baseline("ruff", by_file, counts, data.get("ruff", {}))
    by_file, counts = _run_mypy()
    return _check_against_baseline("mypy", by_file, counts, data.get("mypy", {}))


if __name__ == "__main__":
    raise SystemExit(main())
