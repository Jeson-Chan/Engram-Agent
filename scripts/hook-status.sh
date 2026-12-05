#!/usr/bin/env bash
# Reports whether Antigravity CLI hooks and git pre-commit are enabled in this clone.
#   scripts/hook-status.sh           full report; exit 1 when something expected is missing
#   scripts/hook-status.sh --quiet   print only problems (used by pre-commit; never blocks there)
set -uo pipefail
root=$(git -C "$(dirname "${BASH_SOURCE[0]}")/.." rev-parse --show-toplevel 2>/dev/null) || {
  echo "hook-status: not inside a git repository" >&2; exit 1; }
cd "$root"
quiet=0; [[ "${1:-}" == "--quiet" ]] && quiet=1

problems=()
report() { (( quiet )) || echo "$1"; }

main=""
state=.quality-state
if [[ -f .git ]]; then
  main=$(git worktree list --porcelain | sed -n '1s/^worktree //p')
  [[ -n "$main" ]] && state="$main/.quality-state"
  report "• Linked git worktree of $main (gate file edits permitted here for rule PRs)."
fi

# 1. Antigravity CLI hooks (.agents/hooks.json)
agy_hooks=.agents/hooks.json
agy_stop=0; agy_protect=0
if [[ -f "$agy_hooks" ]]; then
  grep -q 'agy-stop-gate\.mjs' "$agy_hooks" && agy_stop=1
  grep -q 'agy-protect-gate\.mjs' "$agy_hooks" && agy_protect=1
fi
if (( agy_stop )); then
  report "✓ Antigravity CLI Stop hook: registered in $agy_hooks"
else
  problems+=("Antigravity CLI Stop hook is NOT enabled in $agy_hooks")
fi
if (( agy_protect )); then
  report "✓ Antigravity CLI PreToolUse gate protection: registered in $agy_hooks"
else
  problems+=("Antigravity CLI PreToolUse gate protection is NOT enabled in $agy_hooks")
fi

# 2. Git pre-commit hook
if [[ "$(git config core.hooksPath 2>/dev/null || true)" == ".githooks" && -f .githooks/pre-commit ]]; then
  report "✓ pre-commit: enabled (core.hooksPath=.githooks)"
else
  problems+=("pre-commit is NOT enabled in this clone: run git config core.hooksPath .githooks")
fi

# 3. Stop hook runtime proof
if [[ -f "$state/stop-gate-last-run" ]]; then
  report "✓ Stop hook last ran: $(cat "$state/stop-gate-last-run")"
elif (( agy_stop )); then
  report "• Stop hook has not run yet in this clone: start a NEW Antigravity CLI session and end one turn to confirm it fires."
fi

# 4. Waiting rule candidates (Seen >= 2)
ledger=quality/rule-candidates.md
if (( ! quiet )) && [[ -f "$ledger" ]]; then
  waiting=$(awk -F'|' '
    function trim(s) { gsub(/^[ \t]+|[ \t]+$/, "", s); return s }
    /^[ \t]*\|/ {
      if (!col) { for (i = 1; i <= NF; i++) if (tolower(trim($i)) ~ /^seen/) col = i; if (col) kind = (col > 2 ? 2 : 1); next }
      if ($0 ~ /^[ \t]*\|[ \t:|-]+$/) next
      seen = trim($col); sub(/[^0-9].*$/, "", seen)
      if (seen + 0 < 2) next
      blocked = 0; for (i = 1; i <= NF; i++) if (tolower(trim($i)) ~ /^blocked until/) blocked = 1
      if (!blocked) printf "  - %s (seen %d)\n", trim($kind), seen
      next
    }
    col { exit }' "$ledger")
  if [[ -n "$waiting" ]]; then
    echo "• Rule candidates at Seen >= 2 (propose via quality/ADD_RULE.md):"
    echo "$waiting"
  fi
fi

if (( ${#problems[@]} )); then
  echo "✗ Quality gates are not fully enabled in this clone:"
  printf '  - %s\n' "${problems[@]}"
  echo "  Fix: run  bash scripts/install-agent-hooks.sh  then start a new Antigravity CLI session."
  exit 1
fi
(( quiet )) || echo "All gates for this clone are enabled."
exit 0
