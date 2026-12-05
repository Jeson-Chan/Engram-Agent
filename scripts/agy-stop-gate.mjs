#!/usr/bin/env node
// Antigravity CLI Stop hook (https://agy-customizations/docs/hooks.md):
//   - Input (stdin): camelCase JSON { conversationId, cwd, transcriptPath, terminationReason, continuationActive, hookEventName }
//   - Pass -> {} (exit 0)
//   - Fail (within STOP_GATE_MAX_ATTEMPTS, default 2) -> { "decision": "continue", "reason": "..." } (exit 0)
//   - User-canceled / error / max-invocations termination -> {} (never trap a canceled turn)
import { spawnSync } from 'node:child_process';
import { existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const SKIP_REASONS = new Set([
  'USER_CANCELED',
  'ERROR',
  'MAX_INVOCATIONS',
  'MAX_FORCED_INVOCATIONS',
  'MAX_TOKEN_BUDGET_EXCEEDED',
  'TERMINAL_CUSTOM_HOOK',
  'INJECTED_RESPONSE',
]);

export function resolveBash() {
  if (process.platform !== 'win32') return 'bash';
  const gitExec = spawnSync('git', ['--exec-path'], { encoding: 'utf8' });
  if (gitExec.status === 0 && gitExec.stdout.trim()) {
    const cand = path.resolve(gitExec.stdout.trim(), '..', '..', '..', 'bin', 'bash.exe');
    if (existsSync(cand)) return cand;
  }
  for (const p of ['D:\\Git\\bin\\bash.exe', 'C:\\Program Files\\Git\\bin\\bash.exe']) {
    if (existsSync(p)) return p;
  }
  return 'bash';
}

export function resolveRepoRoot(scriptDir) {
  const res = spawnSync('git', ['-C', path.resolve(scriptDir, '..'), 'rev-parse', '--show-toplevel'], {
    encoding: 'utf8',
  });
  return res.status === 0 ? res.stdout.trim() : null;
}

function readCounter(file, sessionId) {
  if (!existsSync(file)) return 0;
  try {
    const [s, c] = readFileSync(file, 'utf8').trim().split(/\s+/);
    const n = Number.parseInt(c ?? '0', 10);
    return s === sessionId && Number.isFinite(n) ? n : 0;
  } catch {
    return 0;
  }
}

export function evaluateStopPayload(payload, { root, runFastCheck }) {
  const reason = String(payload?.terminationReason ?? '');
  if (SKIP_REASONS.has(reason)) {
    return {};
  }

  const fromHost = Boolean(payload?.hookEventName || payload?.conversationId);
  const sessionId = String(payload?.conversationId || 'no-session-id');
  const maxAttempts = Number.parseInt(process.env.STOP_GATE_MAX_ATTEMPTS ?? '2', 10) || 2;
  const stateDir = path.join(root, '.quality-state');
  const counterFile = path.join(stateDir, 'stop-gate-count');
  const lastRunFile = path.join(stateDir, 'stop-gate-last-run');

  mkdirSync(stateDir, { recursive: true });
  if (fromHost) {
    const now = new Date().toISOString().replace('T', ' ').slice(0, 19);
    writeFileSync(lastRunFile, `${now} UTC\n`, 'utf8');
  }

  const check = runFastCheck(root, fromHost ? 'stop-hook' : '');
  if (check.status === 0) {
    if (fromHost) rmSync(counterFile, { force: true });
    return {};
  }

  if (check.status === 3) {
    return {
      decision: 'continue',
      reason:
        'Setup needed before quality checks can run. Run `bash scripts/check.sh --setup`, then finish.\n' +
        check.output,
    };
  }

  const attempts = readCounter(counterFile, sessionId) + 1;
  if (fromHost) writeFileSync(counterFile, `${sessionId} ${attempts}\n`, 'utf8');

  if (attempts > maxAttempts) {
    if (fromHost) rmSync(counterFile, { force: true });
    return {};
  }

  const msg = [
    `Quality checks failed (attempt ${attempts} of ${maxAttempts}). Fix the root cause before finishing.`,
    'Do not add lint or type suppression comments, skip tests, or edit protected gate files here.',
    'If a protected gate file must change, stop and propose it in a separate worktree PR (quality/ADD_RULE.md).',
    check.output.trim(),
  ].join('\n');

  return { decision: 'continue', reason: msg };
}

function defaultRunFastCheck(root, gate) {
  const env = { ...process.env };
  if (gate) env.TRUST_GATE = gate;
  const res = spawnSync(resolveBash(), ['scripts/check.sh', '--fast'], {
    cwd: root,
    env,
    encoding: 'utf8',
    timeout: 110_000,
  });
  return {
    status: res.status ?? 1,
    output: `${res.stdout ?? ''}${res.stderr ?? ''}`.slice(-3000),
  };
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
  const root = resolveRepoRoot(scriptDir);
  if (!root) {
    process.stdout.write('{}\n');
    return;
  }
  const out = evaluateStopPayload(payload, { root, runFastCheck: defaultRunFastCheck });
  process.stdout.write(JSON.stringify(out) + '\n');
}

if (process.argv[1] && path.resolve(process.argv[1]) === path.resolve(fileURLToPath(import.meta.url))) {
  main();
}
