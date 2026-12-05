# Adding a Rule (Engram + Antigravity CLI)

How a corrected mistake becomes a deterministic lint rule or regression test.
**The agent proposes it and, once the user agrees, implements it in a separate worktree and opens a PR.**

## When

- The user corrects a mistake, or a gate/reviewer/bug exposes one.
- A row in `quality/rule-candidates.md` reaches `Seen >= 2` (`bash scripts/hook-status.sh` lists them).
- A confirmed reviewer finding includes a `rule_candidate`.

Finish the current task first, then ask in one plain sentence:
> "This is the second time X happened. May I add a rule for it in a separate worktree and open a pull request?"

## Where: a separate git worktree

Gate files listed in `quality/protected-paths.txt` are protected in the main checkout by Antigravity CLI's
`PreToolUse` hook (`.agents/hooks.json` -> `scripts/agy-protect-gate.mjs`). Rules are added in a separate
worktree on a `rule/<name>` branch where edits to gate files are allowed:

```bash
git worktree add ../Engram-rule-<name> -b rule/<name>
cd ../Engram-rule-<name> && bash scripts/check.sh --setup
```

Use **absolute paths** to files inside the worktree.

## Steps

1. Name the mistake in one sentence with a real `file:line` example.
2. Prefer design/API elimination first; otherwise add an `import-linter` contract or `TP00x` rule in `lint/project_rules.py`.
3. Every rule needs: what/why/how/exception message, violating + compliant fixtures in `lint/fixtures/`, and assertions in `lint/test_project_rules.py`.
4. Run on the whole repo (`python -m lint.project_rules --dump-baseline`). Fix small backlogs immediately; otherwise ratchet via `quality/rule-baselines.json`.
5. Prove the rule fails on a real violation (with `TRUST_GATE_LOG=0`), then restore.
6. Run `bash scripts/check.sh --all`, commit, open a PR (`rule: <short description>`), and remove the worktree after merge.
