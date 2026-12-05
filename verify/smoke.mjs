#!/usr/bin/env node
// End-to-end runtime smoke flow walking verify/feature-map.md against the isolated local stack.
// Writes structured evidence to verify/.state/artifacts/smoke-result.json.
import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import config from './verify.config.mjs';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const ARTIFACT_DIR = path.join(ROOT, config.stateDir, 'artifacts');
const LOG_DIR = path.join(ROOT, config.stateDir, 'logs');
mkdirSync(ARTIFACT_DIR, { recursive: true });

const authHeaders = {
  Authorization: `Bearer ${config.gatewayToken}`,
  'Content-Type': 'application/json',
};

const results = [];

async function step(name, fn) {
  const started = Date.now();
  try {
    const detail = (await fn()) ?? 'ok';
    const ms = Date.now() - started;
    results.push({ step: name, status: 'pass', duration_ms: ms, detail });
    console.log(`✓ smoke:${name} (${ms}ms)`);
  } catch (err) {
    const ms = Date.now() - started;
    results.push({ step: name, status: 'fail', duration_ms: ms, error: String(err.message ?? err) });
    console.error(`✗ smoke:${name} (${ms}ms): ${err.message ?? err}`);
    throw err;
  }
}

function assert(cond, msg) {
  if (!cond) throw new Error(msg);
}

let sessionId = null;
let failed = false;

try {
  await step('health', async () => {
    const res = await fetch(`${config.gatewayUrl}/health`);
    assert(res.status === 200, `expected 200, got ${res.status}`);
    const body = await res.json();
    assert(body.status === 'ok' || body.ok === true, `unexpected health body: ${JSON.stringify(body)}`);
    return body;
  });

  await step('auth_boundary', async () => {
    const r1 = await fetch(`${config.gatewayUrl}/sessions`);
    assert(r1.status === 401, `expected /sessions without token -> 401, got ${r1.status}`);
    const r2 = await fetch(`${config.gatewayUrl}/memory/stats`);
    assert(r2.status === 401, `expected /memory/stats without token -> 401, got ${r2.status}`);
    return { sessions_unauth: r1.status, memory_unauth: r2.status };
  });

  await step('fake_openai_faults', async () => {
    const okRes = await fetch(`${config.fakeOpenAiUrl}/v1/chat/completions`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model: 'fake-model', messages: [{ role: 'user', content: 'ping' }] }),
    });
    assert(okRes.status === 200, `expected fake-openai 200, got ${okRes.status}`);
    const okJson = await okRes.json();
    assert(okJson.choices?.[0]?.message?.content?.includes('ping'), 'fake-openai reply did not echo prompt');

    const r500 = await fetch(`${config.fakeOpenAiUrl}/v1/chat/completions`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'x-fake-fault': '500' },
      body: JSON.stringify({ model: 'fake-model', messages: [{ role: 'user', content: 'ping' }] }),
    });
    assert(r500.status === 500, `expected fault 500, got ${r500.status}`);

    const r429 = await fetch(`${config.fakeOpenAiUrl}/v1/chat/completions`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'x-fake-fault': '429' },
      body: JSON.stringify({ model: 'fake-model', messages: [{ role: 'user', content: 'ping' }] }),
    });
    assert(r429.status === 429, `expected fault 429, got ${r429.status}`);

    const rBad = await fetch(`${config.fakeOpenAiUrl}/v1/chat/completions`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'x-fake-fault': 'bad-json' },
      body: JSON.stringify({ model: 'fake-model', messages: [{ role: 'user', content: 'ping' }] }),
    });
    const badText = await rBad.text();
    let parsed = true;
    try {
      JSON.parse(badText);
    } catch {
      parsed = false;
    }
    assert(!parsed, 'expected bad-json fault to return unparseable JSON');
    return { faults: ['500', '429', 'bad-json'] };
  });

  await step('sessions_crud', async () => {
    const createRes = await fetch(`${config.gatewayUrl}/sessions`, {
      method: 'POST',
      headers: authHeaders,
      body: JSON.stringify({ title: 'trust-pyramid-smoke' }),
    });
    assert(createRes.status === 200 || createRes.status === 201, `create session status ${createRes.status}`);
    const created = await createRes.json();
    sessionId = created.session_id ?? created.id;
    assert(Boolean(sessionId), `missing session_id in ${JSON.stringify(created)}`);

    const listRes = await fetch(`${config.gatewayUrl}/sessions`, { headers: authHeaders });
    assert(listRes.status === 200, `list sessions status ${listRes.status}`);
    const listed = await listRes.json();
    const items = Array.isArray(listed) ? listed : listed.sessions ?? [];
    assert(items.some(s => (s.session_id ?? s.id) === sessionId), 'created session not found in list');
    return { session_id: sessionId };
  });

  await step('error_envelope', async () => {
    const badRes = await fetch(`${config.gatewayUrl}/sessions/${sessionId}/chat`, {
      method: 'POST',
      headers: authHeaders,
      body: JSON.stringify({ message: 'hi', max_loop_steps: 0 }),
    });
    assert(badRes.status === 422, `expected 422 validation envelope, got ${badRes.status}`);
    const body = await badRes.json();
    assert(typeof body.code === 'string' && body.code.length > 0, `missing error code in ${JSON.stringify(body)}`);

    const msgRes = await fetch(`${config.gatewayUrl}/sessions/${sessionId}/messages`, {
      headers: authHeaders,
    });
    assert(msgRes.status === 200, `expected /messages 200, got ${msgRes.status}`);
    return { status: badRes.status, code: body.code, messages_http: msgRes.status };
  });

  await step('status_and_memory', async () => {
    const statusRes = await fetch(`${config.gatewayUrl}/status`, { headers: authHeaders });
    assert(statusRes.status === 200, `expected /status 200, got ${statusRes.status}`);
    const statusBody = await statusRes.json();
    assert(typeof statusBody.context_window === 'number' && statusBody.context_window > 0, `invalid context_window in /status`);
    assert(typeof statusBody.default_max_loop_steps === 'number' && statusBody.default_max_loop_steps > 0, `invalid default_max_loop_steps in /status`);
    assert(typeof statusBody.mcp_tool_count === 'number', `missing mcp_tool_count in /status`);
    assert(Array.isArray(statusBody.tools), `missing tools array in /status`);

    const memRes = await fetch(`${config.gatewayUrl}/memory/stats`, { headers: authHeaders });
    if (process.env.VERIFY_ENABLE_MEMORY === '1') {
      assert(memRes.status === 200, `expected /memory/stats 200 when enabled, got ${memRes.status}`);
    } else {
      assert(memRes.status === 503, `expected /memory/stats 503 when unconfigured, got ${memRes.status}`);
      const body = await memRes.json();
      assert(String(body.detail ?? '').includes('ENGRAM_MEMORY_USE'), `missing hint in ${JSON.stringify(body)}`);
    }
    return { status_http: statusRes.status, memory_http: memRes.status, context_window: statusBody.context_window };
  });

  await step('steer_and_mcp_skills', async () => {
    // Auth boundary on new Phase 4 endpoints
    const u1 = await fetch(`${config.gatewayUrl}/sessions/${sessionId}/steer`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ message: 'unauth' }),
    });
    assert(u1.status === 401, `expected unauth /steer -> 401, got ${u1.status}`);
    const u2 = await fetch(`${config.gatewayUrl}/mcp/servers`);
    assert(u2.status === 401, `expected unauth /mcp/servers -> 401, got ${u2.status}`);
    const u3 = await fetch(`${config.gatewayUrl}/skills`);
    assert(u3.status === 401, `expected unauth /skills -> 401, got ${u3.status}`);

    // Blank steer rejected (422); valid steer queued (200)
    const blankSteer = await fetch(`${config.gatewayUrl}/sessions/${sessionId}/steer`, {
      method: 'POST',
      headers: authHeaders,
      body: JSON.stringify({ message: '   ' }),
    });
    assert(blankSteer.status === 422, `expected blank /steer -> 422, got ${blankSteer.status}`);

    const okSteer = await fetch(`${config.gatewayUrl}/sessions/${sessionId}/steer`, {
      method: 'POST',
      headers: authHeaders,
      body: JSON.stringify({ message: 'smoke steer check' }),
    });
    assert(okSteer.status === 200, `expected valid /steer -> 200, got ${okSteer.status}`);
    const steerJson = await okSteer.json();
    assert(steerJson.queued === true, `expected steer queued=true, got ${JSON.stringify(steerJson)}`);

    // Report endpoint: unauth -> 401, missing session -> 404, valid session -> 200
    const uRep = await fetch(`${config.gatewayUrl}/sessions/${sessionId}/report`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    });
    assert(uRep.status === 401, `expected unauth /report -> 401, got ${uRep.status}`);
    const rep404 = await fetch(`${config.gatewayUrl}/sessions/no-such-session/report`, {
      method: 'POST',
      headers: authHeaders,
      body: JSON.stringify({}),
    });
    assert(rep404.status === 404, `expected missing session /report -> 404, got ${rep404.status}`);
    const repOk = await fetch(`${config.gatewayUrl}/sessions/${sessionId}/report`, {
      method: 'POST',
      headers: authHeaders,
      body: JSON.stringify({ topic: 'smoke report' }),
    });
    assert(repOk.status === 200, `expected valid /report -> 200, got ${repOk.status}`);
    const repJson = await repOk.json();
    assert(typeof repJson.final_report === 'string', `missing final_report in ${JSON.stringify(repJson)}`);

    // MCP & Skills read endpoints return 200 without leaking gateway token
    const mcpRes = await fetch(`${config.gatewayUrl}/mcp/servers`, { headers: authHeaders });
    assert(mcpRes.status === 200, `expected /mcp/servers -> 200, got ${mcpRes.status}`);
    const mcpText = await mcpRes.text();
    assert(!mcpText.includes(config.gatewayToken), '/mcp/servers leaked gateway token');

    const skillRes = await fetch(`${config.gatewayUrl}/skills`, { headers: authHeaders });
    assert(skillRes.status === 200, `expected /skills -> 200, got ${skillRes.status}`);
    const skillInfoRes = await fetch(`${config.gatewayUrl}/skills/info`, { headers: authHeaders });
    assert(skillInfoRes.status === 200, `expected /skills/info -> 200, got ${skillInfoRes.status}`);

    return { steer_queued: true, mcp_http: mcpRes.status, skills_http: skillRes.status };
  });

  await step('server_errors', async () => {
    const gwLog = path.join(LOG_DIR, 'gateway.log');
    assert(existsSync(gwLog), 'missing gateway.log');
    const text = readFileSync(gwLog, 'utf8');
    assert(!text.includes('Traceback (most recent call last)'), 'gateway.log contains Python traceback');
    return 'zero tracebacks';
  });
} catch {
  failed = true;
}

const report = {
  ok: !failed,
  timestamp: new Date().toISOString(),
  gatewayUrl: config.gatewayUrl,
  steps: results,
};
writeFileSync(
  path.join(ARTIFACT_DIR, 'smoke-result.json'),
  JSON.stringify(report, null, 2) + '\n',
  'utf8',
);
process.exitCode = failed ? 1 : 0;
