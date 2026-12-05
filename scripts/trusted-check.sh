#!/usr/bin/env bash
# CI entry point: check the PR's code with the BASE branch's protected gate files.
#   scripts/trusted-check.sh <base-ref> [command...]
set -uo pipefail
cd "$(git rev-parse --show-toplevel)"
base=${1:?usage: scripts/trusted-check.sh <base-ref> [command...]}
shift
[[ $# -gt 0 ]] || set -- bash scripts/check.sh --all

if ! git cat-file -e "$base:scripts/trusted-check.sh" 2>/dev/null; then
  note="Gate bootstrap: $base has no scripts/trusted-check.sh, so this change introduces the gates. Its own gate files are used for this run; trusted checks apply to every change after it merges."
  echo "$note"
  [[ -n "${GITHUB_ACTIONS:-}" ]] && echo "::warning title=Gate bootstrap::$note"
  [[ -n "${GITHUB_STEP_SUMMARY:-}" ]] && echo "**$note**" >> "$GITHUB_STEP_SUMMARY"
  status=0
  "$@" || status=1
  bash scripts/no-suppressions.sh "$base" || status=1
  exit $status
fi

protected=$(git show "$base:quality/protected-paths.txt" 2>/dev/null | grep -vE '^\s*(#|$)')
if [[ -z "$protected" ]]; then
  echo "quality/protected-paths.txt is missing on $base; refusing to run untrusted gates." >&2
  exit 1
fi

changed=()
while IFS= read -r path; do
  if git cat-file -e "$base:${path%/}" 2>/dev/null; then
    if ! git diff --quiet "$base" -- "$path"; then changed+=("$path"); fi
    git checkout -q "$base" -- "$path"
  fi
done <<<"$protected"

if (( ${#changed[@]} )); then
  echo "Note: this PR changes protected quality files; they are NOT used for this run (base versions are):"
  printf '  - %s\n' "${changed[@]}"
  echo "Changes to them take effect after merge."
fi

status=0
"$@" || status=1
if ! suppressions=$(bash scripts/no-suppressions.sh "$base"); then
  status=1
  [[ -n "${TRUST_GATE:-}" && -f scripts/gate-log.sh ]] && bash scripts/gate-log.sh "no new suppression comments" <<<"$suppressions"
fi
echo "$suppressions"
exit $status
