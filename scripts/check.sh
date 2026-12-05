#!/usr/bin/env bash
# Deterministic quality checks for Engram (Trust Pyramid).
#   scripts/check.sh            changes in the working tree (staged + unstaged + untracked)
#   scripts/check.sh --staged   staged changes only (pre-commit)
#   scripts/check.sh --all      everything (CI)
#   scripts/check.sh --fast     only checks marked |fast (Antigravity Stop hook: seconds, not minutes)
#   scripts/check.sh --setup    install dependencies listed in SETUP that are missing
# Exit status: 0 pass, 1 a check failed, 3 dependencies in SETUP are missing.
set -uo pipefail
cd "$(git rev-parse --show-toplevel)"

# trust-pyramid:project-start checks (upgrades keep this section as the project wrote it)
CHECKS=(
  "engram/ lint/ pyproject.toml quality/rule-baselines.json|python: ruff (ratchet)|bash scripts/python-exec.sh scripts/check-ratchet.py ruff|fast,timeout=60"
  "engram/ lint/ quality/rule-baselines.json|python: project AST rules (TP001-TP008)|bash scripts/python-exec.sh -m lint.project_rules --baseline quality/rule-baselines.json|fast,timeout=60"
  "lint/|python: lint rule fixtures|bash scripts/python-exec.sh -m pytest lint/test_project_rules.py -q -rf --tb=short -p no:warnings|fast,timeout=30"
  "engram/ pyproject.toml|python: layer boundaries (import-linter)|bash scripts/python-exec.sh -c 'import sys; from importlinter.cli import lint_imports_command; sys.exit(lint_imports_command([\"--no-cache\"]))'|fast,timeout=90"
  "engram/backend/ docs/configuration.md .env.example|python: config scanner|bash scripts/python-exec.sh -m engram.backend.app.cli.config_scanner --check|fast,timeout=60"
  "engram/ lint/ pyproject.toml quality/rule-baselines.json|python: mypy (ratchet)|bash scripts/python-exec.sh scripts/check-ratchet.py mypy|fast,timeout=240"
  "scripts/ .agents/|hooks: antigravity hook protocol tests|node --test --test-timeout=30000 scripts/agy-hooks.test.mjs|fast,timeout=30"
  ".|no new suppression comments or skipped tests|bash scripts/no-suppressions.sh|fast,timeout=30"
  "engram/ lint/ pyproject.toml|python: Phase 3 security & resilience gates|bash scripts/python-exec.sh -m pytest --timeout=30 engram/backend/tests/v1/unit/sandbox/test_phase3a_security_gates.py engram/backend/tests/v1/unit/multiagent/test_phase3a_security_gates.py engram/backend/tests/v1/unit/mcp/test_phase3b_mcp_security_gates.py engram/backend/tests/v1/unit/skill/test_phase3b_skill_persistence_gates.py engram/backend/tests/v1/unit/memory/test_phase3c_memory_resilience_gates.py engram/backend/tests/v1/unit/gateway/test_memory_api.py -q -rf --tb=short -p no:warnings|timeout=300"
)
# trust-pyramid:project-end checks

# trust-pyramid:project-start local
SETUP=(
  # Python dev tools are resolved by scripts/python-exec.sh (.venv or system Python 3.12).
  # To isolate a fresh worktree with its own venv, run: python -m venv .venv && .venv/bin/pip install -e ".[dev]"
)
NOT_RUN=(
  "sandbox: docker stage5/6 integration|needs live all-in-one-sandbox container image + agent-sandbox SDK; run manually with Docker"
  "full 8-domain pytest suite (2800+ tests)|runs in CI (ci.yml) and before milestone commits; too slow for per-commit hooks"
  "runtime smoke flow (verify/smoke.mjs)|runs in CI (quality-smoke.yml); run locally via node verify/app.mjs up && node verify/smoke.mjs && node verify/app.mjs down"
)
# trust-pyramid:project-end local

missing_setup() {
  local entry path install prefixes
  for entry in ${SETUP[@]+"${SETUP[@]}"}; do
    IFS='|' read -r path install prefixes <<<"$entry"
    [[ -e "$path" ]] || printf '%s|%s|%s\n' "$path" "$install" "${prefixes:-.}"
  done
}
if [[ "${1:-}" == "--setup" ]]; then
  while IFS='|' read -r path install _; do
    [[ -n "$path" ]] || continue
    echo "→ $install"
    bash -c "$install" || echo "✗ failed: $install"
  done <<<"$(missing_setup)"
  if [[ -n "$(missing_setup)" ]]; then echo "✗ still missing:"; missing_setup | sed 's/|.*//; s/^/  /'; exit 1; fi
  echo "✓ dependencies installed"
  exit 0
fi

fast_only=0
if [[ "${1:-}" == "--fast" ]]; then fast_only=1; shift; fi
case "${1:-}" in
  --all) changed="." ;;
  --staged) changed=$(git diff --cached --name-only) ;;
  *) changed=$( { git diff --name-only HEAD 2>/dev/null; git ls-files --others --exclude-standard; } ) ;;
esac

applies() {
  [[ "$changed" == "." ]] && return 0
  local prefix
  for prefix in $1; do
    [[ "$prefix" == "." ]] && return 0
    grep -q "^${prefix}" <<<"$changed" && return 0
  done
  return 1
}

missing=""
while IFS='|' read -r path install prefixes; do
  [[ -n "$path" ]] && applies "$prefixes" && missing+="  missing $path  (installed by: $install)"$'\n'
done <<<"$(missing_setup)"
if [[ -n "$missing" ]]; then
  echo "setup needed in $PWD: dependencies are missing, so no check ran (not a problem in the change)."
  printf '%s' "$missing"
  echo "  Run: bash scripts/check.sh --setup   (in $PWD), then check again."
  exit 3
fi

summarize() {
  local output=$1
  if grep -q 'failing tests:' <<<"$output"; then
    output=$(sed -n '/failing tests:/,$p' <<<"$output")
  elif grep -q 'short test summary info' <<<"$output"; then
    output=$(sed -n '/= FAILURES =/,$p' <<<"$output")
  elif grep -qE '^\s*not ok ' <<<"$output"; then
    output=$(grep -E -A14 '^\s*not ok ' <<<"$output" | grep -vE '^\s*(duration_ms|type|\.\.\.|---)')
  elif grep -qE '^(FAIL|FAILED)\b' <<<"$output"; then
    output=$(grep -E -A15 '^(FAIL|FAILED)\b' <<<"$output")
  fi
  grep -vE '^\s+at |^\s+File ".*site-packages' <<<"$output" | cut -c1-400 | tail -60
}

run_limited() {
  local seconds=$1 command=$2
  if timeout --version 2>/dev/null | grep -q GNU; then
    timeout -k 5 "$seconds" bash -c "$command"
  elif command -v perl >/dev/null 2>&1; then
    perl -e '
      my $seconds = shift;
      my $pid = fork() // die "fork: $!";
      if ($pid == 0) { setpgrp(0, 0); exec @ARGV or exit 127 }
      $SIG{ALRM} = sub { kill "TERM", -$pid; sleep 2; kill "KILL", -$pid; exit 124 };
      alarm $seconds;
      waitpid($pid, 0);
      exit($? & 127 ? 128 + ($? & 127) : $? >> 8);
    ' "$seconds" bash -c "$command"
  else
    bash -c "$command"
  fi
}

unsure=$(missing_setup)
failed=0
for entry in "${CHECKS[@]}"; do
  IFS='|' read -r prefixes label command flags <<<"$entry"
  speed=""; limit=""
  for option in ${flags//,/ }; do
    case "$option" in fast) speed=fast ;; timeout=*) limit=${option#timeout=} ;; esac
  done
  (( fast_only )) && [[ "$speed" != "fast" ]] && continue
  applies "$prefixes" || continue
  [[ "$speed" == fast ]] && default=120 || default=900
  limit=${limit:-${TRUST_CHECK_TIMEOUT:-$default}}
  output=$(run_limited "$limit" "$command" 2>&1); status=$?
  if (( status == 0 )); then
    echo "✓ $label"
    continue
  fi
  if (( status == 124 || status == 137 )); then
    echo "✗ $label (timed out after ${limit}s)"
    output="$output"$'\n'"Timed out after ${limit}s and was stopped."
  else
    echo "✗ $label"
  fi
  summarize "$output"
  [[ -z "$unsure" && -n "${TRUST_GATE:-}" && -f scripts/gate-log.sh ]] && bash scripts/gate-log.sh "$label" <<<"$output"
  failed=1
done

if (( ! fast_only )); then
  for entry in ${NOT_RUN[@]+"${NOT_RUN[@]}"}; do
    IFS='|' read -r label reason <<<"$entry"
    echo "• not run here: $label ($reason)"
  done
fi
if (( failed )) && [[ -n "$unsure" ]]; then
  echo "setup needed in $PWD: these dependencies are missing, so the failures above may come from them:"
  printf '%s\n' "$unsure" | sed 's/^\([^|]*\)|\([^|]*\)|.*$/  missing \1  (installed by: \2)/'
  exit 3
fi
exit $failed
