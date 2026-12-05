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
| Gateway status & memory boundary | `GET /status`, `GET /memory/stats` | Returns `200` when configured or deterministic `503` with `ENGRAM_MEMORY_USE` hint when unconfigured | `status_and_memory` |
| Clean server logs | `verify/.state/logs/gateway.log` | Zero unhandled exceptions or Python tracebacks during smoke run | `server_errors` |
| Docker Sandbox Stage 5/6 | `DockerSandboxProvider` + `all-in-one-sandbox` image | ❌ Requires live Docker sandbox image + `agent-sandbox` SDK (tracked in `NOT_RUN`) | ❌ |
