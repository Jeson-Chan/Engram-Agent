# Engram Quality Rules

- At session start, run `bash scripts/hook-status.sh`; if any gate is off, tell the user to run `bash scripts/install-agent-hooks.sh`.
- Before finishing or committing, run `bash scripts/check.sh` (fast loop: `--fast`; full: `--all`).
- Never disable rules (`# noqa`, `# type: ignore`), skip tests (`@pytest.mark.skip`), or bypass hooks (`--no-verify`).
- All architecture boundaries and AST rules (`TP001`–`TP008`) live in `pyproject.toml` and `lint/project_rules.py` — fix root causes from their error messages.
- For runtime changes, run `node verify/app.mjs up && node verify/smoke.mjs && node verify/app.mjs down` and update `verify/feature-map.md`.
- Gate files (`quality/protected-paths.txt`) are protected in the main checkout; add or change rules only in a separate git worktree (`quality/ADD_RULE.md`).
- Full quality setup, baselines, and workflows: `docs/QUALITY.md`.
