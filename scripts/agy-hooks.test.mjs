// Protocol tests for Engram's Antigravity CLI native hooks (Stop, PreToolUse, SessionStart).
import assert from 'node:assert/strict';
import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { evaluatePreToolUse } from './agy-protect-gate.mjs';
import { evaluateStopPayload } from './agy-stop-gate.mjs';

test('Stop hook passes cleanly and clears counter on exit 0', () => {
  const tmp = mkdtempSync(path.join(tmpdir(), 'agy-stop-pass-'));
  try {
    const out = evaluateStopPayload(
      { hookEventName: 'Stop', conversationId: 'conv-1', terminationReason: 'NO_TOOL_CALL' },
      { root: tmp, runFastCheck: () => ({ status: 0, output: '✓ all ok' }) },
    );
    assert.deepEqual(out, {});
  } finally {
    rmSync(tmp, { recursive: true, force: true });
  }
});

test('Stop hook emits decision=continue on failure and respects max attempt cap', () => {
  const tmp = mkdtempSync(path.join(tmpdir(), 'agy-stop-fail-'));
  try {
    const payload = { hookEventName: 'Stop', conversationId: 'conv-2', terminationReason: 'NO_TOOL_CALL' };
    const failing = () => ({ status: 1, output: '✗ python: project AST rules\napp.py:1: TP004' });

    const r1 = evaluateStopPayload(payload, { root: tmp, runFastCheck: failing });
    assert.equal(r1.decision, 'continue');
    assert.match(r1.reason, /attempt 1 of 2/);

    const r2 = evaluateStopPayload(payload, { root: tmp, runFastCheck: failing });
    assert.equal(r2.decision, 'continue');
    assert.match(r2.reason, /attempt 2 of 2/);

    // 3rd attempt exceeds cap=2 -> lets turn end cleanly
    const r3 = evaluateStopPayload(payload, { root: tmp, runFastCheck: failing });
    assert.deepEqual(r3, {});
  } finally {
    rmSync(tmp, { recursive: true, force: true });
  }
});

test('Stop hook never traps USER_CANCELED or ERROR turns', () => {
  const tmp = mkdtempSync(path.join(tmpdir(), 'agy-stop-cancel-'));
  try {
    let called = false;
    const out = evaluateStopPayload(
      { hookEventName: 'Stop', conversationId: 'conv-3', terminationReason: 'USER_CANCELED' },
      { root: tmp, runFastCheck: () => { called = true; return { status: 1, output: 'fail' }; } },
    );
    assert.deepEqual(out, {});
    assert.equal(called, false);
  } finally {
    rmSync(tmp, { recursive: true, force: true });
  }
});

test('PreToolUse denies editing protected gate files in main checkout and allows feature files', () => {
  const tmp = mkdtempSync(path.join(tmpdir(), 'agy-protect-'));
  try {
    mkdirSync(path.join(tmp, 'quality'), { recursive: true });
    writeFileSync(
      path.join(tmp, 'quality', 'protected-paths.txt'),
      'scripts/\nlint/\n.agents/hooks.json\npyproject.toml\n',
      'utf8',
    );
    const denyLint = evaluatePreToolUse(
      { toolCall: { name: 'edit_file', args: { Path: path.join(tmp, 'lint', 'project_rules.py') } }, cwd: tmp },
      { root: tmp, linkedWorktree: false },
    );
    assert.equal(denyLint.decision, 'deny');
    assert.match(denyLint.reason, /ADD_RULE\.md/);

    const denyHooks = evaluatePreToolUse(
      { toolCall: { name: 'write_file', args: { Path: path.join(tmp, '.agents', 'hooks.json') } }, cwd: tmp },
      { root: tmp, linkedWorktree: false },
    );
    assert.equal(denyHooks.decision, 'deny');

    const allowFeature = evaluatePreToolUse(
      { toolCall: { name: 'edit_file', args: { Path: path.join(tmp, 'engram', 'backend', 'app', 'gateway', 'main.py') } }, cwd: tmp },
      { root: tmp, linkedWorktree: false },
    );
    assert.equal(allowFeature.decision, 'allow');

    // Inside a linked git worktree, gate edits are permitted for rule PRs
    const allowInWorktree = evaluatePreToolUse(
      { toolCall: { name: 'edit_file', args: { Path: path.join(tmp, 'lint', 'project_rules.py') } }, cwd: tmp },
      { root: tmp, linkedWorktree: true },
    );
    assert.equal(allowInWorktree.decision, 'allow');
  } finally {
    rmSync(tmp, { recursive: true, force: true });
  }
});
