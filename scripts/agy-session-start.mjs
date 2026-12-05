#!/usr/bin/env node
// Antigravity CLI SessionStart hook: reminds the agent if pre-commit is not enabled
// or if quality/rule-candidates.md has candidates at Seen >= 2.
import { spawnSync } from 'node:child_process';
import { existsSync, readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { waitingCandidates } from './gate-report.mjs';

export function buildSessionReminder(root) {
  const notices = [];
  const hooksPath = spawnSync('git', ['-C', root, 'config', 'core.hooksPath'], {
    encoding: 'utf8',
  });
  if (hooksPath.status !== 0 || hooksPath.stdout.trim() !== '.githooks') {
    notices.push(
      'Git pre-commit hook is not enabled in this clone. Tell the user to run: bash scripts/install-agent-hooks.sh',
    );
  }
  const ledger = path.join(root, 'quality', 'rule-candidates.md');
  if (existsSync(ledger)) {
    const waiting = waitingCandidates(readFileSync(ledger, 'utf8')).filter(r => !r.blocked);
    if (waiting.length > 0) {
      notices.push(
        `Rule candidates at Seen >= 2 (propose via quality/ADD_RULE.md after current task): ${waiting.map(r => `${r.kind} (seen ${r.seen})`).join('; ')}`,
      );
    }
  }
  if (notices.length === 0) return {};
  return {
    injectSteps: [
      {
        systemMessage: {
          systemMessage: `[Trust Pyramid] ${notices.join(' | ')}`,
        },
      },
    ],
  };
}

function main() {
  const scriptDir = path.dirname(fileURLToPath(import.meta.url));
  const res = spawnSync('git', ['-C', path.resolve(scriptDir, '..'), 'rev-parse', '--show-toplevel'], {
    encoding: 'utf8',
  });
  const root = res.status === 0 ? res.stdout.trim() : path.resolve(scriptDir, '..');
  process.stdout.write(JSON.stringify(buildSessionReminder(root)) + '\n');
}

if (process.argv[1] && path.resolve(process.argv[1]) === path.resolve(fileURLToPath(import.meta.url))) {
  main();
}
