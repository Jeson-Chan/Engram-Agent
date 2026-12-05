#!/usr/bin/env node
// Deterministic gate over AI review findings (red -> green evidence verification).
import { createHash } from 'node:crypto';
import { spawnSync } from 'node:child_process';
import { cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const MIN_REASON_LENGTH = 20;
const CANDIDATES_FILE = 'quality/rule-candidates.md';
const WRONG_REASON = /Cannot find module|ERR_MODULE_NOT_FOUND|does not provide an export named|is not a function|is not defined|SyntaxError|ImportError|ModuleNotFoundError|cannot import name|NameError|AttributeError: module|command not found|No such file or directory/;

function resolveBash() {
  if (process.platform !== 'win32') return 'bash';
  const gitExec = spawnSync('git', ['--exec-path'], { encoding: 'utf8' });
  if (gitExec.status === 0 && gitExec.stdout.trim()) {
    const cand = join(gitExec.stdout.trim(), '..', '..', '..', 'bin', 'bash.exe');
    if (existsSync(cand)) return cand;
  }
  for (const p of ['D:\\Git\\bin\\bash.exe', 'C:\\Program Files\\Git\\bin\\bash.exe']) {
    if (existsSync(p)) return p;
  }
  return 'bash';
}

function defaultBase() {
  if (process.env.REVIEW_BASE_REF) return process.env.REVIEW_BASE_REF;
  const hasRemote = spawnSync('git', ['rev-parse', '--verify', '--quiet', 'origin/main']).status === 0;
  return hasRemote ? 'origin/main' : 'main';
}

function parseArgs(argv) {
  const options = {
    review: '.ai-review/review.json',
    dispositions: 'quality/review-dispositions.json',
    config: 'quality/review.config.json',
    base: null,
    summary: null,
    evidence: true,
    list: false,
  };
  for (let index = 0; index < argv.length; index += 1) {
    const flag = argv[index];
    if (flag === '--no-evidence') options.evidence = false;
    else if (flag === '--list') options.list = true;
    else if (['--review', '--dispositions', '--config', '--base', '--summary'].includes(flag)) {
      options[flag.slice(2)] = argv[++index];
    } else {
      throw new Error(`Unknown argument: ${flag}`);
    }
  }
  return options;
}

export function reviewedSha(text) {
  try { return JSON.parse(text).reviewed_sha ?? null; } catch { return null; }
}

export function extractFindings(text) {
  const candidates = [text];
  const fenced = text.match(/```(?:json)?\s*([\s\S]*?)```/);
  if (fenced) candidates.push(fenced[1]);
  const start = text.search(/[[{]/);
  if (start >= 0) candidates.push(text.slice(start));
  for (const candidate of candidates) {
    try {
      const value = JSON.parse(candidate.trim());
      const findings = Array.isArray(value) ? value : value?.findings;
      if (Array.isArray(findings)) return findings;
    } catch { /* try next */ }
  }
  throw new Error('Review output does not contain a JSON array of findings');
}

const normalize = value => String(value ?? '').trim().replace(/\s+/g, ' ').toLowerCase();
export const findingId = finding => createHash('sha256').update(`${normalize(finding.file)}\n${normalize(finding.summary)}`).digest('hex').slice(0, 8);

function run(command, cwd, timeoutSeconds) {
  const { NODE_TEST_CONTEXT: _ignored, ...env } = process.env;
  const result = spawnSync(resolveBash(), ['-c', command], {
    cwd,
    env,
    encoding: 'utf8',
    timeout: timeoutSeconds * 1000,
  });
  return { code: result.status ?? 1, output: `${result.stdout ?? ''}${result.stderr ?? ''}`.slice(-2000) };
}

export function checkDispositions(findings, dispositions, candidatesText = '') {
  const problems = [];
  for (const finding of findings) {
    const id = findingId(finding);
    const disposition = dispositions[id];
    if (!disposition) {
      problems.push(`${id}: no disposition for "${finding.summary}" (${finding.file}:${finding.line ?? '?'})`);
      continue;
    }
    if (disposition.status === 'rejected') {
      if (String(disposition.reason ?? '').trim().length < MIN_REASON_LENGTH) {
        problems.push(`${id}: rejection needs a concrete reason (at least ${MIN_REASON_LENGTH} characters)`);
      }
    } else if (disposition.status === 'confirmed') {
      if (
        !Array.isArray(disposition.testFiles) ||
        disposition.testFiles.length === 0 ||
        typeof disposition.testCommand !== 'string' ||
        !disposition.testCommand.trim()
      ) {
        problems.push(`${id}: confirmed findings need testFiles (non-empty array) and testCommand`);
      }
    } else if (disposition.status === 'deferred') {
      if (String(disposition.reason ?? '').trim().length < MIN_REASON_LENGTH) {
        problems.push(`${id}: deferral needs a concrete reason (at least ${MIN_REASON_LENGTH} characters)`);
      }
      if (!candidatesText.includes(id)) {
        problems.push(`${id}: deferred findings must be recorded in ${CANDIDATES_FILE} (include the ID)`);
      }
    } else {
      problems.push(`${id}: status must be "confirmed", "rejected" or "deferred"`);
    }
  }
  return problems;
}

const git = (...args) => spawnSync('git', args, { encoding: 'utf8' });

export function validateBase(base) {
  const resolved = git('rev-parse', '--verify', '--quiet', `${base}^{commit}`);
  if (resolved.status !== 0) return `the reviewed commit "${base}" does not exist`;
  const sha = resolved.stdout.trim();
  if (sha === git('rev-parse', 'HEAD').stdout.trim()) {
    return 'the reviewed commit is HEAD itself; commit the fixes on top of the reviewed commit';
  }
  if (git('merge-base', '--is-ancestor', sha, 'HEAD').status !== 0) {
    return `the reviewed commit ${sha.slice(0, 12)} is not an ancestor of HEAD`;
  }
  return null;
}

function proveRedToGreen(findings, dispositions, options, config) {
  const confirmed = findings
    .map(finding => ({ finding, id: findingId(finding), disposition: dispositions[findingId(finding)] }))
    .filter(item => item.disposition?.status === 'confirmed');
  if (!confirmed.length) return [];
  const timeout = config.timeoutSeconds ?? 600;
  const invalid = validateBase(options.base);
  if (invalid) return [invalid];
  console.log(`Red side: ${options.base} (from ${options.baseSource})`);
  const baseDir = mkdtempSync(join(tmpdir(), 'review-gate-base-'));
  const problems = [];
  const added = spawnSync('git', ['worktree', 'add', '--detach', baseDir, options.base], { encoding: 'utf8' });
  if (added.status !== 0) return [`cannot check out base ${options.base}: ${added.stderr.trim()}`];
  try {
    if (config.installCommand) {
      const install = run(config.installCommand, baseDir, timeout);
      if (install.code !== 0) return [`install failed on base:\n${install.output}`];
    }
    for (const { id, disposition } of confirmed) {
      for (const file of disposition.testFiles) {
        if (!existsSync(file)) {
          problems.push(`${id}: test file ${file} does not exist on head`);
          continue;
        }
        mkdirSync(dirname(join(baseDir, file)), { recursive: true });
        cpSync(file, join(baseDir, file));
      }
      const onBase = run(disposition.testCommand, baseDir, timeout);
      if (onBase.code === 0) {
        problems.push(`${id}: the test PASSES on ${options.base}, so it does not demonstrate the problem`);
      } else if (WRONG_REASON.test(onBase.output)) {
        problems.push(`${id}: the test fails on base for the wrong reason:\n${onBase.output.slice(-600)}`);
      }
      const onHead = run(disposition.testCommand, process.cwd(), timeout);
      if (onHead.code !== 0) problems.push(`${id}: the test FAILS on head:\n${onHead.output}`);
    }
  } finally {
    spawnSync('git', ['worktree', 'remove', '--force', baseDir]);
    rmSync(baseDir, { recursive: true, force: true });
  }
  return problems;
}

function summarize(findings, dispositions, problems) {
  const lines = ['## AI review gate', ''];
  if (!findings.length) lines.push('No findings.');
  for (const finding of findings) {
    const id = findingId(finding);
    const disposition = dispositions[id];
    const status = disposition?.status ?? 'MISSING';
    lines.push(`- \`${id}\` **${status}** - ${finding.summary} (${finding.file}:${finding.line ?? '?'})`);
    if (finding.failure_scenario) lines.push(`  - scenario: ${finding.failure_scenario}`);
    if (status === 'rejected' || status === 'deferred') lines.push(`  - reason: ${disposition.reason}`);
    if (status === 'confirmed') lines.push(`  - evidence: ${disposition.testFiles.join(', ')}`);
  }
  lines.push('', problems.length ? `### Gate failed\n${problems.map(p => `- ${p}`).join('\n')}` : '### Gate passed');
  return lines.join('\n');
}

export function main(argv = process.argv.slice(2)) {
  const options = parseArgs(argv);
  if (!existsSync(options.review)) {
    console.error(`Review output not found at ${options.review}. The AI review job must run first (fails closed).`);
    return 1;
  }
  const reviewText = readFileSync(options.review, 'utf8');
  const findings = extractFindings(reviewText);
  if (options.base) options.baseSource = '--base';
  else if (reviewedSha(reviewText)) {
    options.base = reviewedSha(reviewText);
    options.baseSource = 'review.json reviewed_sha';
  } else {
    options.base = defaultBase();
    options.baseSource = process.env.REVIEW_BASE_REF ? 'REVIEW_BASE_REF' : 'default branch';
  }
  if (options.list) {
    for (const finding of findings) console.log(`${findingId(finding)}  ${finding.file}:${finding.line ?? '?'}  ${finding.summary}`);
    return 0;
  }
  const dispositions = existsSync(options.dispositions)
    ? JSON.parse(readFileSync(options.dispositions, 'utf8')).findings ?? {}
    : {};
  const config = existsSync(options.config) ? JSON.parse(readFileSync(options.config, 'utf8')) : {};
  const candidatesText = existsSync(CANDIDATES_FILE) ? readFileSync(CANDIDATES_FILE, 'utf8') : '';
  const problems = checkDispositions(findings, dispositions, candidatesText);
  if (!problems.length && options.evidence) problems.push(...proveRedToGreen(findings, dispositions, options, config));
  const summary = summarize(findings, dispositions, problems);
  console.log(summary);
  if (options.summary) writeFileSync(options.summary, summary);
  return problems.length ? 1 : 0;
}

if (process.argv[1] && realpathSync(process.argv[1]) === realpathSync(fileURLToPath(import.meta.url))) {
  process.exit(main());
}
