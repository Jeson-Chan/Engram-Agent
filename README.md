<div align="center">

<p><img src="docs/assets/engram-logo.gif" alt="ENGRAM" width="640" /></p>

# Engram

A research assistant that remembers you. It runs right in your terminal (TUI/CLI): ask a question, get deep-researched answers and reports; come back later and it still knows what you were working on, even after a restart, or after its fast cache is wiped. All clients execute through a unified Gateway-First FastAPI runtime with Bearer authentication and automatic local lifecycle management.

[![License: MIT](https://img.shields.io/badge/License-MIT-7c6ff0?style=for-the-badge)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12+-45c4b8?style=for-the-badge)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-web%20service-009488?style=for-the-badge)](https://fastapi.tiangolo.com/)
[![LangGraph](https://img.shields.io/badge/LangGraph-agent%201.x-5aa9e5?style=for-the-badge)](https://github.com/langchain-ai/langgraph)
[![Redis](https://img.shields.io/badge/Redis-hot%20cache-DC382D?style=for-the-badge)](https://redis.io/)
[![Postgres](https://img.shields.io/badge/Postgres-memory-4169E1?style=for-the-badge)](https://www.postgresql.org/)
[![Docker](https://img.shields.io/badge/Docker-compose-2496ED?style=for-the-badge)](https://www.docker.com/)

[简体中文](README.zh-CN.md) · English · [日本語](README.ja.md)

</div>

---

## Features

- **Live chat** — reasoning, searches and the answer appear while they happen, not after a spinner
- **Research mode** — one question becomes a streamed report you can revisit any time
- **Long-term memory** — sessions survive restarts; wiping the fast cache loses nothing
- **Runs in the terminal** — full-screen TUI (`engram`), scrolling CLI (`engram cli`), and scripted runs (`engram run`)
- **Gateway-First execution** — FastAPI gateway backs all execution, SSE streaming (`Last-Event-ID` resume), sessions, memory, MCP, and skills (`/docs` for Swagger)

## Demo

## Installation

Needs Python 3.12+ and a DeepSeek API key (any OpenAI-compatible provider also works).

```bash
git clone https://github.com/Jeson-Chan/Engram-Agent.git
cd Engram-Agent
pip install -e ".[dev]"
```

## Quick Start

```bash
engram init
engram doctor
engram
```

The first local launch asks for an API key (or run `engram init`). `engram` (TUI), `engram cli`, and `engram run` all execute via the FastAPI gateway: in local mode `GatewaySupervisor` transparently starts and manages a loopback gateway (`127.0.0.1:8000`) with an auto-generated 256-bit Bearer token. `engram doctor` gives an optional health check (capability matrix + connectivity).

To connect to a remote gateway (non-loopback URL; no local `.env` required):

```bash
export ENGRAM_GATEWAY_AUTH_TOKEN=your-secret-token
engram --gateway-url https://gateway.example.com:8000
```

Inside the cockpit:

| Keys | Action |
|---|---|
| `Ctrl+K` | session switcher / new session |
| `Ctrl+O` | Run timeline (history + persisted events) |
| `Ctrl+G` | Memory panel (hot/cold/forgotten counts) |
| `Ctrl+U` | Inspector (model/mode/capabilities + runtime environment) |
| `Esc` | close any overlay |

## Gateway (Unified Execution Surface)

All TUI, CLI, and single-run commands execute through the FastAPI gateway (`engram/backend/app/gateway/`), which exposes execution (`/sessions/{id}/chat`, `/research`, `/cancel`, `/steer`, `/report`, `/messages`, SSE `/runs/{run_id}/stream` with `Last-Event-ID` resume), sessions, status (`/status`, `/capabilities`), `/mcp/servers`, `/skills`, and `/memory` (consistent hot/cold deletion via `DELETE /memory/traces`).

**Security boundary:** non-loopback binds and containers enforce **fail-closed** `Authorization: Bearer <token>` on all endpoints except `GET /health` (returning `401` if `ENGRAM_GATEWAY_AUTH_TOKEN` is unset or mismatched).

### Local backend (automatic or manual)

Normally you just run `engram` / `engram cli` / `engram run` and `GatewaySupervisor` manages the loopback gateway automatically. To run a standalone gateway manually (Swagger at `/docs`):

```bash
python -m engram.backend.app.gateway --port 8000
```

Memory stays Markdown (single tier) unless you configure Redis/PG (`/guide` in the TUI can walk you through it). Config changes to `.env` need a gateway restart.

### Docker backend

Set `ENGRAM_GATEWAY_AUTH_TOKEN` in `.env` (or your environment) because the container binds `0.0.0.0:8000` under fail-closed auth:

```bash
export ENGRAM_GATEWAY_AUTH_TOKEN=replace-with-strong-token
docker compose up -d
```

Then connect from the host TUI/CLI:

```bash
engram --gateway-url http://127.0.0.1:8000
```

Memory tiers (Redis hot / Postgres cold) are injected by compose — no DSN needed in `.env`. Config changes require rebuilding the containers:

```bash
docker compose up -d --build
```

Compose-injected DSNs always take precedence over `.env`.

## Security & Known Limitations

- **Local sandbox policy:** `LocalSandboxProvider` uses `LocalSecurityGuard` (fail-closed command allowlist and workspace path containment; arbitrary interpreters and shell expansions are blocked). For full arbitrary shell execution, use `DockerSandboxProvider` container isolation.
- **MCP credential redaction:** MCP config persistence and audit logs redact sensitive headers/env/args before writing to disk or returning errors to the LLM.
- **Built-in web search:** `web_search` (DuckDuckGo) needs outbound network access; on restricted networks it returns no results. Research flows can rely on sandbox tools and seeded memories.

## License

[MIT](LICENSE)
