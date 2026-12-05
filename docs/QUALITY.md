# Engram Quality System (Trust Pyramid)

## Configuration Summary

- **Profile**: `lite` (default — deterministic static gates + custom AST/boundary rules + isolated runtime smoke + Trusted CI + evidence-based PR review gate skeleton).
- **Maintainer Mode**: Single maintainer (`@Jeson-Chan`) on public repository `Jeson-Chan/Engram-Agent` (default branch `main`).
- **Host Agent**: **Antigravity CLI** (native `.agents/hooks.json` with `SessionStart`, `Stop`, and `PreToolUse` gate protection + root `AGENTS.md`).
- **Tech Stack**: Python 3.12 (`FastAPI`, `LangGraph`, `Redis`, `PostgreSQL`, `SQLite`, `pytest`), Node.js 24 (`verify/` isolated harness & hook adapters).

## Tooling & Version Choices

| Tool | Version / Spec | Purpose |
| --- | --- | --- |
| `ruff` | `>=0.16.0` (installed `0.16.7`) | Fast Python lint (`E4/E7/E9/F/W`), ratcheted via `quality/rule-baselines.json` |
| `mypy` | `>=1.14.0` (installed `2.4.1`) | Static type checking on `lint/`, `gateway/`, `memory/adapters/`, `sandbox/guards/`, `mcp/guards/`, ratcheted |
| `import-linter` | `>=2.3` | Architecture layer boundary enforcement (`pyproject.toml` `[tool.importlinter]`, 3 contracts) |
| `lint/project_rules.py` | Custom AST (`TP001`–`TP008`) | Engram-specific invariants (env centralization, model/HTTP adapters, storage drivers, no `print()`, no `shell=True`, no silent swallowed exceptions, no excuse comments, no unguarded `0.0.0.0` binds) |
| `config_scanner --check` | Built-in AST scanner | Keeps `docs/configuration.md` and `.env.example` synchronized with code env reads |
| `pytest` + `pytest-timeout` | `>=7.4.4`, `>=2.3.1` | Deterministic unit, security, and live Postgres + Redis resilience gates (30s per-test timeout) |
| `verify/` (`fake-openai.mjs` + `app.mjs` + `smoke.mjs`) | Node 24 native | Isolated local verification stack (ports `14010` / `18765`, zero real API keys) |

## Layer 1 Architecture Boundaries

| Layer | Paths | Allowed Dependencies | Enforced By |
| --- | --- | --- | --- |
| Gateway routes | `engram/backend/app/gateway/{memory,execution,status}_api.py` | `app/schemas`, `app/services`, `agents/*` protocols | `import-linter` Contract 3 + `TP003`, `TP004`, `TP006`, `TP008` |
| Agents & Domain | `engram/backend/agents/` | Protocols, adapters | `import-linter` Contract 1 (no upward import of `app.gateway/cli/tui`) |
| Memory Schema & Strategies | `engram/backend/agents/memory/{schema,strategies}/` | Pure domain + `MemoryStore` protocol | `import-linter` Contract 2 (no direct `psycopg`/`fastapi`) |
| AI & Config Entry | `engram/backend/agents/config/` | LLM SDKs, `os.environ` | `TP001`, `TP002`, `config_scanner --check` |
| Sandbox Runtime | `engram/backend/agents/sandbox/runtimes/local_runtime.py` | Only permitted `shell=True` site (guarded by fail-closed `LocalSecurityGuard`) | `TP005` |

## Layer 2 Ratchet Baselines (Initial Snapshot: 2026-12-05)

All counts live in `quality/rule-baselines.json`. **New files must have 0 violations; legacy file counts may only decrease.**

| Check / Rule | Initial Existing Violations | Scope Policy |
| --- | --- | --- |
| `TP002` (Model SDK / HTTP outside adapters) | **0** | Global 0-tolerance |
| `TP003` (Redis / Postgres outside adapters) | **0** | Global 0-tolerance |
| `TP004` (`print()` in gateway/agents) | **0** (fixed 1 stray call in `prompts/manager.py`) | Global 0-tolerance |
| `TP005` (`subprocess shell=True`) | **0** | Global 0-tolerance |
| `TP007` (Excuse comments) | **0** | Global 0-tolerance |
| `TP008` (Unguarded `uvicorn.run` / `0.0.0.0`) | **0** | Global 0-tolerance |
| `TP001` (Raw `os.environ` / `os.getenv`) | 129 across 40 legacy files | Ratcheted (0 on new files) |
| `TP006` (Silent `except Exception: pass/return []` in gateway/memory) | 4 across 3 legacy files | Ratcheted (0 on new files) |
| `ruff` (`E4/E7/E9/F/W`) | 342 across legacy files | Ratcheted (0 on new files) |
| `mypy` (core guarded packages) | 201 across legacy files | Ratcheted (0 on new files) |
| `import-linter` (3 contracts) | **0 broken** (1 tracked legacy ignore in `pg_checkpointer.py:43`) | Global 0-tolerance |

## Gates & One-Time Setup

1. **Local hooks**: run `bash scripts/install-agent-hooks.sh` (enables `git config core.hooksPath .githooks` and installs `.agents/hooks.json`), then start a new Antigravity CLI session.
2. **GitHub Branch Protection (Single Maintainer on `main`)**:
   - `Settings -> Branches -> Add branch protection rule` for `main`
   - Check **Require a pull request before merging** (leave *Require approvals* unchecked so single maintainer is not self-blocked)
   - Check **Require status checks to pass before merging** → require `check` (`quality.yml`) and `smoke` (`quality-smoke.yml`)
   - `.github/CODEOWNERS` still highlights gate-file changes in PRs, and `scripts/trusted-check.sh` enforces the base branch's gate files on every PR.
3. **Optional CI AI Review**: after adding a reviewer API key secret in GitHub Actions, copy `quality/install/quality-review.yml` to `.github/workflows/quality-review.yml` and add `review-gate` to required status checks.

## Phase 8 Proof & Verification Log

Recorded on branch `feat/trust-pyramid` (2026-12-05):

- **Full static + fast gate suite (`bash scripts/check.sh --all`)**: **PASS** (exit `0`, 32s) — `ruff` ratchet, `TP001`–`TP008` AST rules, lint fixtures (`3 passed`), `import-linter` (`3 kept, 0 broken`), `config_scanner`, `mypy` ratchet, Antigravity hook protocol tests (`4 passed`), `no-suppressions.sh`, and Phase 3 security & resilience gates.
- **Isolated Runtime Smoke (`node verify/app.mjs up && node verify/smoke.mjs && node verify/app.mjs down`)**: **PASS** (exit `0`, 11s) — all 7 smoke checks passed (`health`, `auth_boundary`, `fake_openai_faults`, `sessions_crud`, `error_envelope`, `status_and_memory`, `server_errors`), zero server tracebacks.
- **Non-vacuous gate probes (`TRUST_GATE_LOG=0`, all reverted cleanly)**:
  - `lint/project_rules.py`: **CAUGHT** injected `redis` import (`TP003`) and `print()` (`TP004`) → exit `1` with fix-it messages.
  - `ruff` ratchet: **CAUGHT** unused import above baseline (`1 > 0`) → exit `1`.
  - `import-linter`: **CAUGHT** `gateway.memory_api -> redis` (`2 kept, 1 broken`) → exit `1`.
  - `no-suppressions.sh`: **CAUGHT** injected suppression comment → exit `1` with exact `file:line`.
  - `scripts/agy-protect-gate.mjs`: **DENIED** editing `scripts/check.sh` with `{"decision":"deny", ...}`.
  - `scripts/agy-session-start.mjs`: **INJECTED** `SessionStart` systemMessage when git pre-commit hook was inactive.
- **End-to-End Demo + Blind Review (no hints, demo removed after proof)**:
  - `check.sh --fast` blocked temporary demo file on `TP001` and `config_scanner` drift (`docs/configuration.md`).
  - Independent blind subagent reviewer (`quality/reviewer-prompt.md`, zero hints) returned valid JSON finding **6/6** issues (plaintext token leak, missing `caller_user_id` IDOR check, unredacted `raw_headers`, swallowed exception masking `503`, `TP001`, plus unplanted `SessionRegistry.get_session` interface mismatch) and generated a `TP006` enhancement candidate recorded in `quality/rule-candidates.md`.
- **Fresh Clone Verification**: Verified in an isolated temporary clone (all `scripts/check.sh --all` + `verify/smoke.mjs` green, `100755` executable bits and `i/lf` line endings confirmed).
