## What changed (plain language)

<!-- What a user or operator will notice. Avoid code jargon. -->

## Evidence

- [ ] `bash scripts/check.sh --all` passes
- [ ] `node verify/app.mjs up && node verify/smoke.mjs && node verify/app.mjs down` passes (`verify/.state/artifacts/smoke-result.json`)
- [ ] Live Postgres + Redis tests pass (if storage, memory, or checkpoint paths changed)
- [ ] `verify/feature-map.md` and `verify/smoke.mjs` updated for new user-visible endpoints or capabilities

## AI review

<!-- One line per finding: ID, confirmed (test name, red -> green) or rejected/deferred (reason). -->

## Rules or tests added

<!-- Which mistakes can no longer happen because of this PR. -->
