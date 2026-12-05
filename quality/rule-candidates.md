# Rule candidates

Mistakes that are not a lint rule or a test yet. The agent keeps this ledger and turns entries
into rules via `quality/ADD_RULE.md`.

- Add a row the first time a mistake is corrected and nothing catches it yet. Bump `Seen` each time it recurs.
- At `Seen` 2 or more, after the current task, ask the user whether to turn it into a rule or test in a separate worktree PR.
- If a real blocker comes first, start "Why not a rule yet" with `Blocked until <what>`.

| Kind of mistake | Seen | Examples (file:line, date) | Why not a rule yet | Plan |
| --- | --- | --- | --- | --- |
| `agents` layer reverse-importing `app.gateway.entry` | 1 | `engram/backend/agents/runtime/pg_checkpointer.py:43` (2026-12-05) | Blocked until `assert_loop_compatible_for_pg` moves to `engram/backend/agents/runtime/` | Relocate helper down to `agents/runtime/` and remove `ignore_imports` from `pyproject.toml` |
| Broad `except Exception:` returning non-empty dict literal without logging/re-raising in gateway/memory | 1 | Blind review demo probe (2026-12-05) | `TP006` currently flags `pass`/`None`/`[]`/`{}` returns; non-empty dict fallback still needs careful false-positive audit | Audit gateway handlers and extend `TP006` in a worktree PR if pattern recurs (`Seen >= 2`) |
