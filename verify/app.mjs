#!/usr/bin/env node
// Isolated local verification stack lifecycle CLI:
//   node verify/app.mjs up      -> check isolated ports, reset state DBs, start fake-openai + Gateway
//   node verify/app.mjs down    -> stop all managed processes cleanly
//   node verify/app.mjs status  -> report running processes and health
//   node verify/app.mjs errors  -> print error/traceback lines from process logs
import { spawn, spawnSync } from 'node:child_process';
import {
  existsSync,
  mkdirSync,
  openSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from 'node:fs';
import net from 'node:net';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import config from './verify.config.mjs';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const STATE_DIR = path.join(ROOT, config.stateDir);
const LOG_DIR = path.join(STATE_DIR, 'logs');
const ARTIFACT_DIR = path.join(STATE_DIR, 'artifacts');
const PIDS_FILE = path.join(STATE_DIR, 'pids.json');

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

function isPortOpen(port) {
  return new Promise(resolve => {
    const socket = net.createConnection({ host: '127.0.0.1', port });
    socket.once('connect', () => {
      socket.destroy();
      resolve(true);
    });
    socket.once('error', () => {
      socket.destroy();
      resolve(false);
    });
  });
}

function killPid(pid) {
  if (!pid || typeof pid !== 'number') return;
  try {
    if (process.platform === 'win32') {
      spawnSync('taskkill', ['/F', '/T', '/PID', String(pid)], { stdio: 'ignore' });
    } else {
      process.kill(-pid, 'SIGKILL');
    }
  } catch {
    try {
      process.kill(pid, 'SIGKILL');
    } catch {
      // already exited
    }
  }
}

function loadPids() {
  if (!existsSync(PIDS_FILE)) return {};
  try {
    return JSON.parse(readFileSync(PIDS_FILE, 'utf8'));
  } catch {
    return {};
  }
}

async function waitForReady(procSpec, logFile) {
  const deadline = Date.now() + (procSpec.timeoutMs ?? 30_000);
  while (Date.now() < deadline) {
    if (procSpec.ready?.url) {
      try {
        const res = await fetch(procSpec.ready.url);
        if (res.ok) return;
      } catch {
        // not ready yet
      }
    } else if (procSpec.ready?.log && existsSync(logFile)) {
      const content = readFileSync(logFile, 'utf8');
      if (content.includes(procSpec.ready.log)) return;
    }
    await sleep(250);
  }
  const tail = existsSync(logFile)
    ? readFileSync(logFile, 'utf8').split(/\r?\n/).slice(-30).join('\n')
    : '(no log)';
  throw new Error(`Timed out waiting for ${procSpec.name} readiness.\nLog tail:\n${tail}`);
}

async function cmdUp() {
  mkdirSync(LOG_DIR, { recursive: true });
  mkdirSync(ARTIFACT_DIR, { recursive: true });

  // Refuse to start if any declared port is already occupied (avoid talking to another app)
  for (const spec of config.processes) {
    if (await isPortOpen(spec.port)) {
      console.error(
        `Port 127.0.0.1:${spec.port} (${spec.name}) is already in use. ` +
          `Run "node verify/app.mjs down" or stop the conflicting process first.`,
      );
      process.exit(1);
    }
  }

  // Fresh state DBs on every `up` (reproducible baseline)
  for (const dbFile of ['gateway.db', 'checkpoints.db']) {
    rmSync(path.join(STATE_DIR, dbFile), { force: true });
  }

  const pids = {};
  try {
    for (const spec of config.processes) {
      const logFile = path.join(LOG_DIR, `${spec.name}.log`);
      rmSync(logFile, { force: true });
      const outFd = openSync(logFile, 'a');
      const [exe, ...args] = spec.command;
      const child = spawn(exe, args, {
        cwd: ROOT,
        env: { ...process.env, ...spec.env },
        detached: true,
        stdio: ['ignore', outFd, outFd],
        windowsHide: true,
      });
      child.unref();
      pids[spec.name] = { pid: child.pid, port: spec.port, logFile };
      writeFileSync(PIDS_FILE, JSON.stringify(pids, null, 2) + '\n', 'utf8');
      await waitForReady(spec, logFile);
      console.log(`✓ ${spec.name} ready on 127.0.0.1:${spec.port} (pid=${child.pid})`);
    }
  } catch (err) {
    for (const entry of Object.values(pids)) killPid(entry.pid);
    rmSync(PIDS_FILE, { force: true });
    console.error(`✗ verify stack startup failed: ${err.message}`);
    process.exit(1);
  }
}

function cmdDown() {
  const pids = loadPids();
  for (const [name, entry] of Object.entries(pids)) {
    killPid(entry.pid);
    console.log(`✓ stopped ${name} (pid=${entry.pid})`);
  }
  rmSync(PIDS_FILE, { force: true });
}

async function cmdStatus() {
  const pids = loadPids();
  if (Object.keys(pids).length === 0) {
    console.log('verify stack is stopped');
    return;
  }
  for (const [name, entry] of Object.entries(pids)) {
    const up = await isPortOpen(entry.port);
    console.log(`${up ? '✓' : '✗'} ${name} port=${entry.port} pid=${entry.pid}`);
  }
}

function cmdErrors() {
  const pids = loadPids();
  let found = 0;
  for (const spec of config.processes) {
    const logFile = pids[spec.name]?.logFile ?? path.join(LOG_DIR, `${spec.name}.log`);
    if (!existsSync(logFile)) continue;
    const lines = readFileSync(logFile, 'utf8').split(/\r?\n/);
    const errs = lines.filter(line => /Traceback|CRITICAL|ERROR:.*Exception|Unhandled/.test(line));
    if (errs.length > 0) {
      found += errs.length;
      console.log(`=== ${spec.name} errors ===`);
      console.log(errs.slice(-30).join('\n'));
    }
  }
  if (found === 0) console.log('✓ no server errors found in verify logs');
  process.exit(found > 0 ? 1 : 0);
}

const cmd = process.argv[2] ?? 'status';
if (cmd === 'up') await cmdUp();
else if (cmd === 'down') cmdDown();
else if (cmd === 'status') await cmdStatus();
else if (cmd === 'errors') cmdErrors();
else {
  console.error('Usage: node verify/app.mjs <up|down|status|errors>');
  process.exit(2);
}
