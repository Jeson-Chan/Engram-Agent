#!/usr/bin/env bash
# Enables local git pre-commit hooks and installs/verifies Antigravity CLI hooks (.agents/hooks.json).
#   bash scripts/install-agent-hooks.sh          ask before each change
#   bash scripts/install-agent-hooks.sh --yes    apply without asking
set -uo pipefail
root=$(git -C "$(dirname "${BASH_SOURCE[0]}")/.." rev-parse --show-toplevel) || exit 1
cd "$root"
yes=0; [[ "${1:-}" == "--yes" || "${1:-}" == "-y" ]] && yes=1

ask() {
  (( yes )) && return 0
  if [[ ! -t 0 ]]; then echo "  Not applied: no terminal to ask. Run it in a terminal, or with --yes."; return 1; fi
  local answer; read -r -p "  $1 [y/N] " answer; [[ "$answer" =~ ^[Yy] ]]
}

if [[ -f quality/install/antigravity-hooks.json ]]; then
  if [[ ! -f .agents/hooks.json ]] || ! cmp -s quality/install/antigravity-hooks.json .agents/hooks.json; then
    echo ".agents/hooks.json  (from quality/install/antigravity-hooks.json)"
    if ask "Install/update Antigravity CLI hooks in .agents/hooks.json?"; then
      mkdir -p .agents
      [[ -f .agents/hooks.json ]] && cp .agents/hooks.json .agents/hooks.json.bak
      cp quality/install/antigravity-hooks.json .agents/hooks.json
      echo "  applied"
    else
      echo "  skipped"
    fi
  else
    echo ".agents/hooks.json: ✓ already up to date"
  fi
fi

if [[ -f .githooks/pre-commit && "$(git config core.hooksPath 2>/dev/null || true)" != ".githooks" ]]; then
  echo "pre-commit  (git config core.hooksPath .githooks, this clone only)"
  if ask "Enable the pre-commit hook?"; then
    git config core.hooksPath .githooks
    echo "  applied"
  else
    echo "  skipped"
  fi
fi

echo
bash scripts/hook-status.sh
