#!/usr/bin/env node
// Antigravity CLI PreToolUse hook protecting Trust Pyramid gate files in the main checkout.
//   - Matches edit_file|write_file
//   - If target Path is listed in quality/protected-paths.txt inside the main checkout ->
//       {"decision": "deny", "reason": "..."} (exit 0)
//   - If editing inside a dedicated linked git worktree (.git is a file) ->
//       {"decision": "allow"} (rule-writing workflow per quality/ADD_RULE.md)
import { spawnSync } from 'node:child_process';
import { existsSync, readFileSync, statSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

function norm(p) {
  return path.resolve(p).replace(/\\/g, '/').toLowerCase();
}

export function loadProtectedPaths(root) {
  const file = path.join(root, 'quality', 'protected-paths.txt');
  if (!existsSync(file)) return [];
  return readFileSync(file, 'utf8')
    .split(/\r?\n/)
    .map(l => l.trim())
    .filter(l => l && !l.startsWith('#'));
}

export function isLinkedWorktree(dir) {
  const dotGit = path.join(dir, '.git');
  if (!existsSync(dotGit)) return false;
  try {
    return statSync(dotGit).isFile();
  } catch {
    return false;
  }
}

export function evaluatePreToolUse(payload, { root, protectedPaths = null, linkedWorktree = null }) {
  const toolName = String(payload?.toolCall?.name ?? '');
  if (!['edit_file', 'write_file'].includes(toolName)) {
    return { decision: 'allow' };
  }
  const args = payload?.toolCall?.args ?? {};
  const targetRaw = args.Path ?? args.path ?? args.TargetFile ?? '';
  if (!targetRaw || typeof targetRaw !== 'string') {
    return { decision: 'allow' };
  }

  const baseDir = payload?.cwd ? path.resolve(payload.cwd) : root;
  const targetAbs = path.isAbsolute(targetRaw) ? path.resolve(targetRaw) : path.resolve(baseDir, targetRaw);
  const rootNorm = norm(root);
  const targetNorm = norm(targetAbs);

  // Target outside this repo checkout (e.g., artifacts or a separate rule worktree) -> allow
  if (targetNorm !== rootNorm && !targetNorm.startsWith(rootNorm + '/')) {
    return { decision: 'allow' };
  }

  // Linked git worktree: gate edits are allowed by design (reviewed via PR)
  const inWorktree = linkedWorktree !== null ? linkedWorktree : isLinkedWorktree(root);
  if (inWorktree) {
    return { decision: 'allow' };
  }

  const rel = targetNorm.slice(rootNorm.length + 1);
  const patterns = protectedPaths ?? loadProtectedPaths(root);
  for (const entry of patterns) {
    const clean = entry.replace(/\\/g, '/').replace(/^\.\//, '').toLowerCase();
    if (clean.endsWith('/')) {
      if (rel.startsWith(clean)) {
        return {
          decision: 'deny',
          reason:
            `Protected quality gate path "${rel}" cannot be edited in the main checkout. ` +
            'Follow quality/ADD_RULE.md: create a separate git worktree on a rule/<name> branch and open a PR.',
        };
      }
    } else if (rel === clean || rel.startsWith(clean + '/')) {
      return {
        decision: 'deny',
        reason:
          `Protected quality gate file "${rel}" cannot be edited in the main checkout. ` +
          'Follow quality/ADD_RULE.md: create a separate git worktree on a rule/<name> branch and open a PR.',
      };
    }
  }
  return { decision: 'allow' };
}

function main() {
  let raw = '';
  try {
    if (!process.stdin.isTTY) raw = readFileSync(0, 'utf8');
  } catch {
    raw = '';
  }
  let payload = {};
  if (raw.trim()) {
    try {
      payload = JSON.parse(raw);
    } catch {
      payload = {};
    }
  }
  const scriptDir = path.dirname(fileURLToPath(import.meta.url));
  const res = spawnSync('git', ['-C', path.resolve(scriptDir, '..'), 'rev-parse', '--show-toplevel'], {
    encoding: 'utf8',
  });
  const root = res.status === 0 ? res.stdout.trim() : path.resolve(scriptDir, '..');
  const out = evaluatePreToolUse(payload, { root });
  process.stdout.write(JSON.stringify(out) + '\n');
}

if (process.argv[1] && path.resolve(process.argv[1]) === path.resolve(fileURLToPath(import.meta.url))) {
  main();
}
