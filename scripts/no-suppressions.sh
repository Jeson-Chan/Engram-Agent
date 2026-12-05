#!/usr/bin/env bash
# Fails when a change ADDS a suppression comment (# noqa, # type: ignore, eslint-disable, ...)
# or, in test files, a skipped or focused test (@pytest.mark.skip, pytest.skip(), ...).
set -uo pipefail
cd "$(git rev-parse --show-toplevel)"

PATTERN='(eslint|oxlint|biome)-disable|@ts-(ignore|nocheck|expect-error)|#[[:space:]]*noqa|#[[:space:]]*type:[[:space:]]*ignore|pylint:[[:space:]]*disable|//[[:space:]]*nolint|@SuppressWarnings|istanbul ignore|c8 ignore|NOLINT'
SKIP_PATTERN='(^|[^A-Za-z0-9_$])(it|test|describe|suite|context|bench)[[:space:]]*[.][[:space:]]*(skip|only|todo)([^A-Za-z0-9_$]|$)|(^|[^A-Za-z0-9_$.])(xit|xtest|xdescribe|fit|fdescribe)[[:space:]]*[(]|[{,][[:space:]]*(skip|only)[[:space:]]*:[[:space:]]*(true|["`'"'"'])|[A-Za-z_$][A-Za-z0-9_$]*[[:space:]]*[.][[:space:]]*(skip|todo)[[:space:]]*[(][[:space:]]*([)]|["`'"'"'])|@pytest[.]mark[.](skip|skipif|xfail)|pytest[.](skip|xfail)[[:space:]]*[(]|@unittest[.](skip|skipIf|skipUnless|expectedFailure)|[.]skipTest[(]|(^|[^A-Za-z0-9_])[tb][.]Skip(f|Now)?[(]'
TEST_FILE='(^|/)(tests?|__tests__|spec|e2e)/|[.](test|spec)[.][cm]?[jt]sx?$|_test[.](go|py)$|(^|/)test_[^/]*[.]py$'
allowed=quality/allowed-suppressions.txt

self=scripts/no-suppressions.sh
excludes=(':(exclude)lint/fixtures' ':(exclude,glob)**/fixtures/**' ":(exclude)$self" ':(exclude)AGENTS.md' ':(exclude)docs/QUALITY.md' ':(exclude,glob)**/skills/trust-pyramid/**')
if [[ $# -gt 0 ]]; then
  diff=$(git diff "$1" -- . "${excludes[@]}")
else
  diff=$( { git diff HEAD -- . "${excludes[@]}"; git ls-files --others --exclude-standard -z -- . "${excludes[@]}" | xargs -0 -I{} git diff --no-index /dev/null {} 2>/dev/null; } )
fi

scan() {
  awk -v pattern="$1" -v files="$2" '
    /^\+\+\+ / { file = substr($0, 7); next }
    /^@@/ { match($0, /\+[0-9]+/); line = substr($0, RSTART + 1, RLENGTH - 1) - 1; next }
    /^\+/ { line++; if ((files == "" || file ~ files) && substr($0, 2) ~ pattern) print file ":" line ": " substr($0, 2); next }
    /^ / { line++ }
  ' <<<"$diff"
}
hits=$(scan "$PATTERN" "")
skips=$(scan "$SKIP_PATTERN" "$TEST_FILE")

if [[ -f "$allowed" ]] && grep -qvE '^\s*(#|$)' "$allowed"; then
  hits=$(grep -vFf <(grep -vE '^\s*(#|$)' "$allowed") <<<"$hits" || true)
  skips=$(grep -vFf <(grep -vE '^\s*(#|$)' "$allowed") <<<"$skips" || true)
fi

status=0
if [[ -n "$hits" ]]; then
  echo "✗ new suppression comments"
  echo "$hits" | cut -c1-200
  echo "Do not switch checks off. Fix the code the check is pointing at. If an exception is truly needed,"
  echo "add the exact line to quality/allowed-suppressions.txt with a reason; a code owner must approve it."
  status=1
fi
if [[ -n "$skips" ]]; then
  echo "✗ new skipped or focused tests"
  echo "$skips" | cut -c1-200
  echo "Do not skip a failing test to pass a gate: fix the code or test, or register in quality/allowed-suppressions.txt."
  status=1
fi
(( status )) && exit 1
echo "✓ no new suppression comments or skipped tests"
