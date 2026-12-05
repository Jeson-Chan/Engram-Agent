// Project-specific settings for Engram's isolated local verification stack.
// All ports are non-default so they never collide with developer services.
import { existsSync } from 'node:fs';
import path from 'node:path';

export function resolvePython() {
  if (process.env.ENGRAM_PYTHON && existsSync(process.env.ENGRAM_PYTHON)) {
    return process.env.ENGRAM_PYTHON;
  }
  const candidates = [
    path.resolve('.venv/Scripts/python.exe'),
    path.resolve('.venv/bin/python'),
    'D:/Python/Python312/python.exe',
  ];
  for (const cand of candidates) {
    if (existsSync(cand)) return cand;
  }
  return process.platform === 'win32' ? 'python' : 'python3';
}

const FAKE_OPENAI_PORT = Number(process.env.VERIFY_FAKE_OPENAI_PORT ?? 14010);
const GATEWAY_PORT = Number(process.env.VERIFY_GATEWAY_PORT ?? 18765);
const GATEWAY_TOKEN = process.env.VERIFY_GATEWAY_TOKEN ?? 'engram-verify-token-local';

export default {
  gatewayUrl: `http://127.0.0.1:${GATEWAY_PORT}`,
  fakeOpenAiUrl: `http://127.0.0.1:${FAKE_OPENAI_PORT}`,
  gatewayToken: GATEWAY_TOKEN,
  stateDir: 'verify/.state',

  processes: [
    {
      name: 'fake-openai',
      port: FAKE_OPENAI_PORT,
      command: [process.execPath, 'verify/fake-openai.mjs'],
      env: {
        FAKE_OPENAI_PORT: String(FAKE_OPENAI_PORT),
      },
      ready: { url: `http://127.0.0.1:${FAKE_OPENAI_PORT}/health` },
      timeoutMs: 15_000,
    },
    {
      name: 'gateway',
      port: GATEWAY_PORT,
      command: [
        resolvePython(),
        '-m',
        'engram.backend.app.gateway',
        '--host',
        '127.0.0.1',
        '--port',
        String(GATEWAY_PORT),
      ],
      env: {
        ENGRAM_GATEWAY_HOST: '127.0.0.1',
        ENGRAM_GATEWAY_PORT: String(GATEWAY_PORT),
        ENGRAM_GATEWAY_AUTH_TOKEN: GATEWAY_TOKEN,
        ENGRAM_GATEWAY_DB: 'verify/.state/gateway.db',
        ENGRAM_CHECKPOINT_SQLITE_PATH: 'verify/.state/checkpoints.db',
        ENGRAM_CHECKPOINT_DSN: '',
        ENGRAM_PG_DSN: '',
        ENGRAM_RUNS_PG_DSN: '',
        OPENAI_API_KEY: 'fake-verify-key-123456',
        OPENAI_BASE_URL: `http://127.0.0.1:${FAKE_OPENAI_PORT}/v1`,
        OPENAI_ENABLED: 'true',
        OPENAI_MODEL: 'fake-model',
        DEEPSEEK_ENABLED: 'false',
        ANTHROPIC_ENABLED: 'false',
        GEMINI_ENABLED: 'false',
        QWEN_ENABLED: 'false',
        ZHIPU_ENABLED: 'false',
        ENGRAM_DEFAULT_PROVIDER: 'openai',
        ENGRAM_SANDBOX_USE: '',
        ENGRAM_MCP_ENABLED: 'false',
        ENGRAM_SKILL_ENABLED: 'false',
        ENGRAM_MULTIAGENT_ENABLED: 'false',
        ENGRAM_MEMORY_USE: process.env.VERIFY_ENABLE_MEMORY === '1' ? 'default' : '',
        ENGRAM_MEMORY_PG_DSN: process.env.ENGRAM_TEST_PG_DSN ?? '',
        ENGRAM_REDIS_URL: process.env.ENGRAM_TEST_REDIS_URL ?? '',
        PYTHONUTF8: '1',
      },
      ready: { url: `http://127.0.0.1:${GATEWAY_PORT}/health` },
      timeoutMs: 45_000,
    },
  ],
};
