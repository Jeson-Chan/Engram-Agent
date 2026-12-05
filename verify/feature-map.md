# Engram Feature Map (Layer 3 Runtime Verification)

Maps user-facing Gateway API & backend runtime contracts to automated smoke steps in `verify/smoke.mjs`.
When adding a new user-facing endpoint or runtime capability, add a row here and a corresponding step in `verify/smoke.mjs`.

| Feature | How to reach it | Works when | Smoke step |
| --- | --- | --- | --- |
| Gateway health probe | `GET /health` (no token) | Returns HTTP `200` with healthy status JSON | `health` |
| Auth boundary enforcement | `GET /sessions`, `GET /memory/stats` without Bearer token | Returns HTTP `401` when `ENGRAM_GATEWAY_TOKEN` is set | `auth_boundary` |
| Fake model server & fault injection | `POST /v1/chat/completions` on `fake-openai` (`x-fake-fault: 500/429/bad-json`) | Deterministic reply + exact fault responses without real API keys | `fake_openai_faults` |
| Session CRUD lifecycle | `POST /sessions` → `GET /sessions/{id}` → `GET /sessions` | Session persists in isolated Gateway DB and lists back cleanly | `sessions_crud` |
| Stable validation error envelope & message replay | `POST /sessions/{id}/chat` with `max_loop_steps=0` + `GET /sessions/{id}/messages` | Returns HTTP `422` with structured error envelope (`code`, `detail`) and `200` on replay | `error_envelope` |
| Gateway status & memory boundary | `GET /status`, `GET /memory/stats` | Returns `200` with enriched client metadata (`context_window`, `mcp_tool_count`, `tools`, `default_max_loop_steps`) and deterministic `503` on unconfigured memory | `status_and_memory` |
| Session Steer & Report parity | `POST /sessions/{id}/steer`, `POST /sessions/{id}/report` | Steer rejects blank (`422`) and enqueues valid message onto session `thread_id`; unauthenticated calls return `401` | `steer_and_mcp_skills` |
| MCP & Skill controlled endpoints | `GET /mcp/servers`, `GET /skills`, `GET /skills/info` | Protected by Bearer auth (`401` without token); returns sanitized server/skill state with zero plaintext credentials | `steer_and_mcp_skills` |
| Clean server logs | `verify/.state/logs/gateway.log` | Zero unhandled exceptions or Python tracebacks during smoke run | `server_errors` |
| Docker Sandbox Stage 5/6 | `DockerSandboxProvider` + `all-in-one-sandbox` image | ❌ Requires live Docker sandbox image + `agent-sandbox` SDK (tracked in `NOT_RUN`) | ❌ |
