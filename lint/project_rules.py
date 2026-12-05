"""Engram Trust Pyramid project lint rules (TP001-TP008).

Deterministic AST + comment checks encoding Engram's architecture boundaries and
real failure modes caught in Phase 1-3 reviews. Every error message states:
what is wrong, why, how to fix it, and the sanctioned exception path.

Usage:
    python -m lint.project_rules [paths...]
    python -m lint.project_rules --baseline quality/rule-baselines.json
    python -m lint.project_rules --update-baseline quality/rule-baselines.json
"""

from __future__ import annotations

import argparse
import ast
import io
import json
import re
import sys
import tokenize
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

ENV_ALLOWED_PREFIXES = (
    "engram/backend/agents/config/",
    "engram/backend/app/cli/config_scanner.py",
)

MODEL_HTTP_ALLOWED_PREFIXES = (
    "engram/backend/agents/config/provider_config.py",
    "engram/backend/agents/config/fallback_model.py",
    "engram/backend/app/client/",
    "engram/backend/app/bootstrap.py",
    "engram/backend/agents/sandbox/docker/readiness.py",
    "engram/backend/agents/skill/hub/sources/",
    "engram/backend/agents/middlewares/tool_call_middleware.py",
)
MODEL_HTTP_MODULES = frozenset({
    "openai",
    "langchain_openai",
    "langchain_deepseek",
    "langchain_anthropic",
    "langchain_google_genai",
    "httpx",
    "requests",
    "aiohttp",
})

STORAGE_DRIVER_ALLOWED_PREFIXES = (
    "engram/backend/agents/memory/adapters/",
    "engram/backend/agents/memory/bootstrap.py",
    "engram/backend/agents/memory/consolidation_worker.py",
    "engram/backend/agents/memory/strategies/default/strategy.py",
    "engram/backend/agents/runtime/pg_checkpointer.py",
    "engram/backend/agents/runtime/pg_run_store.py",
    "engram/backend/app/gateway/session_store.py",
    "engram/backend/app/cli/probes.py",
)
STORAGE_DRIVER_MODULES = frozenset({"redis", "psycopg", "psycopg_pool"})

PRINT_GUARDED_PREFIXES = (
    "engram/backend/app/gateway/",
    "engram/backend/agents/",
)
PRINT_ALLOWED_EXACT = frozenset({
    "engram/backend/agents/memory/adapters/migration.py",
    "engram/backend/agents/memory/consolidation_worker.py",
})

SHELL_TRUE_ALLOWED = frozenset({
    "engram/backend/agents/sandbox/runtimes/local_runtime.py",
})

SILENT_EXCEPT_GUARDED_PREFIXES = (
    "engram/backend/app/gateway/",
    "engram/backend/agents/memory/adapters/",
)

BIND_ALL_ALLOWED_PREFIXES = (
    "engram/backend/app/gateway/main.py",
    "engram/backend/app/gateway/auth.py",
    "engram/backend/app/gateway/entry.py",
    "engram/backend/app/gateway/__main__.py",
    "engram/backend/agents/sandbox/",
)

EXCUSE_RE = re.compile(
    r"\b(hack|workaround|temporary fix|temp fix|for now|quick fix|patch for now)\b",
    re.IGNORECASE,
)

MESSAGES: dict[str, str] = {
    "TP001": (
        "Environment variable read outside engram/backend/agents/config/. "
        "Centralized env reads prevent config drift and ensure config_scanner stays accurate. "
        "Fix: add a typed field in engram/backend/agents/config/ and pass config in, then run config_scanner. "
        "Exception: legacy files tracked in quality/rule-baselines.json (ratchet only down)."
    ),
    "TP002": (
        "Model SDK or HTTP client '{module}' imported outside sanctioned adapters. "
        "Direct calls bypass timeout, retry cap, fallback model, and credential redaction. "
        "Fix: use engram.backend.agents.config.provider_config or engram.backend.app.client.gateway_client. "
        "Exception: register a new dedicated adapter module in lint/project_rules.py via PR."
    ),
    "TP003": (
        "Storage driver '{module}' imported outside storage adapters. "
        "Direct Redis/Postgres calls break hot/cold consistency and multi-tenant partition isolation. "
        "Fix: depend on MemoryStore / SessionStore / RunStore protocols instead. "
        "Exception: storage adapter modules under memory/adapters/, runtime/pg_*.py, or cli/probes.py."
    ),
    "TP004": (
        "print() called in gateway/agent library code. "
        "Raw stdout bypasses structured logging and risks leaking secrets or user content. "
        "Fix: use logging.getLogger(__name__) with redacted fields. "
        "Exception: CLI entrypoints under engram/backend/app/cli/ or explicit __main__ scripts."
    ),
    "TP005": (
        "subprocess shell=True used outside sandbox/runtimes/local_runtime.py. "
        "Host shell execution bypasses LocalSecurityGuard allowlist and working-dir confinement. "
        "Fix: pass an argv list with shell=False, or execute through Sandbox.execute_command(). "
        "Exception: none outside sandbox/runtimes/local_runtime.py."
    ),
    "TP006": (
        "Silent exception swallowing (bare except or except Exception: pass/return []) in gateway/storage code. "
        "Swallowing backend errors hides Postgres/Redis outages behind false 404 or empty-list 200 responses. "
        "Fix: log and re-raise (mapping storage outages to HTTP 503 in gateway routes). "
        "Exception: legacy lines tracked in quality/rule-baselines.json (ratchet only down)."
    ),
    "TP007": (
        "Comment excuses a workaround ('{word}'). "
        "Agents copy workarounds left in the repository. "
        "Fix: solve the root cause and delete the comment. "
        "Exception: if genuinely deferred, track it in quality/rule-candidates.md instead of code comments."
    ),
    "TP008": (
        "Unguarded uvicorn.run or 0.0.0.0 bind outside controlled gateway entrypoint. "
        "Binding all interfaces without ENGRAM_GATEWAY_HOST + token validation can bypass authentication. "
        "Fix: start the server via engram.backend.app.gateway.main / entry.py so host and auth share one config source. "
        "Exception: gateway entry modules (main.py, auth.py, entry.py, __main__.py)."
    ),
}


@dataclass(frozen=True)
class Violation:
    path: str
    line: int
    code: str
    message: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.code} {self.message}"


def _matches_prefix(rel: str, prefixes: tuple[str, ...]) -> bool:
    return any(rel == p or rel.startswith(p) for p in prefixes)


def _relative(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _reads_env(node: ast.AST) -> bool:
    if isinstance(node, ast.Attribute) and node.attr in {"environ", "getenv"}:
        return isinstance(node.value, ast.Name) and node.value.id == "os"
    if isinstance(node, ast.ImportFrom) and node.module == "os":
        return any(alias.name in {"environ", "getenv"} for alias in node.names)
    return False


def _imported_modules(node: ast.AST) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom) and node.module:
        return [node.module]
    return []


def _is_shell_true_node(node: ast.AST) -> bool:
    if isinstance(node, ast.keyword) and node.arg == "shell":
        return isinstance(node.value, ast.Constant) and node.value.value is True
    if isinstance(node, ast.Dict):
        for k, v in zip(node.keys, node.values):
            if (
                isinstance(k, ast.Constant)
                and k.value == "shell"
                and isinstance(v, ast.Constant)
                and v.value is True
            ):
                return True
    return False


def _is_silent_except(handler: ast.ExceptHandler) -> bool:
    # Bare `except:` is always flagged
    if handler.type is None:
        return True
    is_broad = isinstance(handler.type, ast.Name) and handler.type.id in {
        "Exception",
        "BaseException",
    }
    if not is_broad:
        return False
    if len(handler.body) != 1:
        return False
    stmt = handler.body[0]
    if isinstance(stmt, ast.Pass):
        return True
    if isinstance(stmt, ast.Return):
        if isinstance(stmt.value, ast.List) and len(stmt.value.elts) == 0:
            return True
    return False


def _is_unguarded_bind(node: ast.AST) -> bool:
    if isinstance(node, ast.Call):
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr == "run"
            and isinstance(func.value, ast.Name)
            and func.value.id == "uvicorn"
        ):
            return True
    if isinstance(node, ast.Constant) and node.value == "0.0.0.0":
        return True
    return False


def check_source(source: str, rel: str) -> list[Violation]:
    found: list[Violation] = []
    tree = ast.parse(source, filename=rel)

    env_allowed = _matches_prefix(rel, ENV_ALLOWED_PREFIXES)
    model_allowed = _matches_prefix(rel, MODEL_HTTP_ALLOWED_PREFIXES)
    storage_allowed = _matches_prefix(rel, STORAGE_DRIVER_ALLOWED_PREFIXES)
    check_print = (
        _matches_prefix(rel, PRINT_GUARDED_PREFIXES) and rel not in PRINT_ALLOWED_EXACT
    )
    shell_allowed = rel in SHELL_TRUE_ALLOWED
    check_silent = _matches_prefix(rel, SILENT_EXCEPT_GUARDED_PREFIXES)
    bind_allowed = _matches_prefix(rel, BIND_ALL_ALLOWED_PREFIXES)

    for node in ast.walk(tree):
        lineno = getattr(node, "lineno", 0)
        if not env_allowed and _reads_env(node):
            found.append(Violation(rel, lineno, "TP001", MESSAGES["TP001"]))
        if not model_allowed:
            for module in _imported_modules(node):
                top = module.split(".")[0]
                if module in MODEL_HTTP_MODULES or top in MODEL_HTTP_MODULES:
                    found.append(
                        Violation(rel, lineno, "TP002", MESSAGES["TP002"].format(module=module))
                    )
        if not storage_allowed:
            for module in _imported_modules(node):
                top = module.split(".")[0]
                if module in STORAGE_DRIVER_MODULES or top in STORAGE_DRIVER_MODULES:
                    found.append(
                        Violation(rel, lineno, "TP003", MESSAGES["TP003"].format(module=module))
                    )
        if (
            check_print
            and isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "print"
        ):
            found.append(Violation(rel, node.lineno, "TP004", MESSAGES["TP004"]))
        if not shell_allowed and _is_shell_true_node(node):
            found.append(Violation(rel, lineno, "TP005", MESSAGES["TP005"]))
        if check_silent and isinstance(node, ast.ExceptHandler) and _is_silent_except(node):
            found.append(Violation(rel, node.lineno, "TP006", MESSAGES["TP006"]))
        if not bind_allowed and _is_unguarded_bind(node):
            found.append(Violation(rel, lineno, "TP008", MESSAGES["TP008"]))

    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == tokenize.COMMENT and (match := EXCUSE_RE.search(token.string)):
            found.append(
                Violation(
                    rel,
                    token.start[0],
                    "TP007",
                    MESSAGES["TP007"].format(word=match.group(0)),
                )
            )
    return sorted(found, key=lambda v: (v.line, v.code))


def _iter_python_files(paths: list[Path], root: Path) -> list[Path]:
    files: list[Path] = []
    for base in paths:
        if base.is_dir():
            for p in sorted(base.rglob("*.py")):
                rel_parts = set(p.relative_to(root).parts) if p.is_relative_to(root) else set(p.parts)
                if "tests" in rel_parts or "__pycache__" in rel_parts or "fixtures" in rel_parts:
                    continue
                files.append(p)
        elif base.is_file() and base.suffix == ".py":
            files.append(base)
    return files


def check_paths(
    paths: list[Path],
    root: Path,
    as_rel: dict[Path, str] | None = None,
) -> list[Violation]:
    found: list[Violation] = []
    files = list(as_rel.keys()) if as_rel is not None else _iter_python_files(paths, root)
    for file in files:
        rel = (as_rel or {}).get(file, _relative(file, root))
        found.extend(check_source(file.read_text(encoding="utf-8"), rel))
    return found


def apply_ratchet(
    violations: list[Violation],
    baseline: dict[str, dict[str, int]],
) -> list[Violation]:
    """Ratchet mode: allow <= baseline count per (rule, file); fail on any increase or new file."""
    by_rule_file: dict[tuple[str, str], list[Violation]] = {}
    for v in violations:
        by_rule_file.setdefault((v.code, v.path), []).append(v)

    failing: list[Violation] = []
    for (code, rel), items in sorted(by_rule_file.items()):
        allowed = int(baseline.get(code, {}).get(rel, 0))
        if len(items) > allowed:
            failing.extend(items[allowed:])
    return failing


def build_baseline(violations: list[Violation]) -> dict[str, dict[str, int]]:
    counts: dict[str, Counter[str]] = {}
    for v in violations:
        counts.setdefault(v.code, Counter())[v.path] += 1
    return {
        code: dict(sorted(counter.items()))
        for code, counter in sorted(counts.items())
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Engram Trust Pyramid AST rules (TP001-TP008)")
    parser.add_argument("paths", nargs="*", help="Paths to check (default: engram/backend)")
    parser.add_argument(
        "--baseline",
        type=Path,
        default=None,
        help="Path to quality/rule-baselines.json for ratchet checking",
    )
    parser.add_argument(
        "--dump-baseline",
        action="store_true",
        help="Print current rule counts as JSON and exit 0",
    )
    args = parser.parse_args(argv)

    root = Path(__file__).resolve().parents[1]
    targets = [Path(p) if Path(p).is_absolute() else root / p for p in args.paths] or [
        root / "engram" / "backend"
    ]
    violations = check_paths(targets, root)

    if args.dump_baseline:
        sys.stdout.write(json.dumps(build_baseline(violations), indent=2, sort_keys=True) + "\n")
        return 0

    if args.baseline is not None and args.baseline.is_file():
        raw = json.loads(args.baseline.read_text(encoding="utf-8"))
        rule_baseline = raw.get("project_rules", {}) if isinstance(raw, dict) else {}
        violations = apply_ratchet(violations, rule_baseline)

    for v in violations:
        sys.stdout.write(f"{v}\n")
    return 1 if violations else 0


if __name__ == "__main__":
    raise SystemExit(main())
