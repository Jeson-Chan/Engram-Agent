# Engram — Usage Guide

> Complete guide for installing, configuring, and operating Engram.
>
> **Languages:** [English](usage.md) · [简体中文](usage.zh-CN.md)

---

## Table of Contents

- [Requirements](#requirements)
- [Installation](#installation)
- [Configuration](#configuration)
- [Launch Modes & Architecture Overview](#launch-modes--architecture-overview)
- [Commands](#commands)
- [Skill System](#skill-system)
- [Long-Term Memory](#long-term-memory)
- [Multi-Agent](#multi-agent)
- [Sandbox](#sandbox)
- [MCP Tools](#mcp-tools)
- [Model & Provider Switching](#model--provider-switching)
- [Docker Deployment](#docker-deployment)
- [Configuration Scenarios](#configuration-scenarios)
- [Usage Tips](#usage-tips)
- [TUI Guide](#tui-guide)
- [Development & Quality Gates](#development--quality-gates)
- [Troubleshooting](#troubleshooting)
- [FAQ](#faq)

---

## Requirements

| Item | Requirement |
|------|-------------|
| Python | 3.12+ |
| PostgreSQL | Required persistence layer (`docker compose up -d postgres` or a local PostgreSQL instance matching `ENGRAM_PG_DSN`) |
| OS | Windows / Linux / macOS |
| LLM API Key | At least one configured provider (e.g. DeepSeek, OpenAI, Qwen, Anthropic, Gemini, Zhipu, or Custom OpenAI-compatible) |
| Docker | Recommended for local PostgreSQL (`docker compose up -d postgres`); required for `DockerSandboxProvider` or full Compose deployment |
| Node.js | Node.js 24 recommended (for MCP stdio servers and `@earendil-works/pi-coding-agent` Pi specialist) |

---

## Installation

### 1. Clone

```bash
git clone https://github.com/Jeson-Chan/Engram-Agent.git
cd Engram-Agent
```

### 2. Virtual Environment

**Windows (PowerShell):**
```powershell
python -m venv .venv
.venv\Scripts\activate
```

**Linux / macOS:**
```bash
python3 -m venv .venv
source .venv/bin/activate
```

> Or use conda: `conda create -n engram python=3.12 && conda activate engram`

### 3. Install

```bash
# Base runtime (DeepSeek + OpenAI-compatible providers + Gateway + TUI/CLI)
pip install -e .

# Development tools (pytest, ruff, mypy, import-linter, fakeredis)
pip install -e ".[dev]"

# Docker container sandbox SDK support (agent-sandbox)
pip install -e ".[docker]"

# Optional LLM providers (individual or all)
pip install -e ".[anthropic,gemini,ollama]"
pip install -e ".[providers]"
```

### 4. Configure

```bash
engram init
```

Follow the prompts to enter your API key and accept the auto-generated 256-bit `ENGRAM_GATEWAY_AUTH_TOKEN` (or enter a custom one). `engram init` writes `.env` with your keys, gateway auth token, and default `ENGRAM_PG_DSN`.

Or copy `.env.example` manually:

```bash
cp .env.example .env
```

Edit `.env` — fill in at least one API key, set a strong `ENGRAM_GATEWAY_AUTH_TOKEN`, and uncomment `ENGRAM_PG_DSN`:

```env
DEEPSEEK_API_KEY=sk-your-key-here
ENGRAM_GATEWAY_AUTH_TOKEN=replace-with-strong-token
ENGRAM_PG_DSN=postgresql://engram:engram@localhost:5432/engram
```

### 5. Start Full Stack & Verify

```bash
docker compose up -d
engram doctor
engram
```

You should see the Engram Industrial Stencil logo and welcome screen (or launch the containerized TUI directly via `docker compose run --rm agent`).

---

## Configuration

The complete, always-current variable list — name, default, reading module, purpose — is generated from the code into **[configuration.md](configuration.md)**. CI fails if the document or `.env.example` drifts from the code.

```bash
engram init            # probe the host, ask for keys + MCP/sandbox consent, write explicit .env
engram init --force    # back up existing .env to .env.bak and regenerate
engram doctor          # capability matrix (on / off / broken) + connectivity
engram doctor --json   # JSON output for CI or scripts
```

`engram init` asks for an LLM key, an optional Tavily key, and two power-granting questions (MCP, sandbox). Both stay **off** unless you say yes. Read-only features (memory, skills) are enabled from probe results, and `ENGRAM_PG_DSN` is written explicitly. Docker Compose injects internal DSNs (`ENGRAM_PG_DSN`, `ENGRAM_REDIS_URL`) automatically.

### Live Config Reload (`GET /config` & `PUT /config`)

The Gateway exposes `GET /config` (returns non-secret `.env` keys plus `configured_secrets` names, never secret values) and `PUT /config` (validates keys, writes `.env`, updates locale when `ENGRAM_LOCALE` changes, and calls `runtime.reload_from_env` to hot-reload non-startup settings while returning `restart_required` / `restart_required_keys` for startup-only fields). In the TUI, `Ctrl+B` and `/guide` read/write your **local** `.env` and never mutate a remote gateway.

### Enabling the sandbox (power-granting)

**Local sandbox (host/container process guarded by `LocalSecurityGuard`):**
```env
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.local.local_sandbox_provider:LocalSandboxProvider
```

**Docker sandbox (container isolation):**
```env
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.docker.docker_sandbox_provider:DockerSandboxProvider
```

> Docker mode: pull the image first — `docker pull ghcr.io/agent-infra/sandbox:latest`
>
> Windows + WSL2 Docker: set `ENGRAM_SANDBOX_EXECUTOR=wsl`

### Enabling MCP (power-granting)

```env
ENGRAM_MCP_ENABLED=true
```

Servers are declared in `.engram/mcp_servers.yaml` (see [MCP Tools](#mcp-tools)). `engram doctor` reports `broken` and names the missing path if the switch is on but the file is absent.

---

## Launch Modes & Architecture Overview

### Gateway-First Architecture & Middleware Pipeline

All user entrypoints (`engram`, `engram run`) run through the **Gateway-First** FastAPI execution surface (`engram/backend/app/gateway/`):

- **Local mode** (loopback URL, default `http://127.0.0.1:8000`): `GatewaySupervisor` transparently starts, health-checks, and manages a loopback gateway with an auto-generated 256-bit Bearer token persisted in `.engram/gateway.runtime.json`, and shuts it down cleanly via `POST /internal/shutdown` when all clients exit.
- **Remote / Container mode** (`--gateway-url <url>` or `ENGRAM_GATEWAY_URL` pointing to a non-loopback host such as `https://gateway.example.com:8000` or in-container `http://gateway:8000`, or `ENGRAM_DOCKER=1`): connects directly with `ENGRAM_GATEWAY_AUTH_TOKEN` (`Authorization: Bearer <token>`), skipping local `.env` and the first-run wizard. Non-loopback and container gateways enforce **fail-closed** authentication: if `ENGRAM_GATEWAY_AUTH_TOKEN` is missing or mismatched, every endpoint except `GET /health` returns `401`.

**`LeaderAgent` Middleware Pipeline (`engram/backend/agents/leader/factory.py`):**

1. **Context Governance** (`build_governance_middlewares`: public observation/budget layers + `DefaultStrategy`)
2. **Per-Request Knobs & Steer** (`RuntimeKnobsMiddleware`, `SteerMiddleware`)
3. **System & Skills** (`SystemContextMiddleware`, conditional `SkillInjectionMiddleware`, `SkillMetricsMiddleware`, and Expert-only `SkillActivationMiddleware`)
4. **Metadata & Audit** (`TitleMiddleware`, `RunJournalMiddleware`, conditional `McpAuditMiddleware`)
5. **Sandbox & Memory** (conditional `SandboxMiddleware`, `MemoryMiddleware` for L4 recall/extract, `MemoryConsolidationMiddleware` for L5 queue submission)
6. **Execution Guards & Orchestration** (`RoundBudgetMiddleware`, `HelpRequestMiddleware`, `DanglingToolCallMiddleware`, `LoopDetectionMiddleware`, `ToolCallMiddleware`, conditional `OrchestrationMiddleware`)
7. **Verification & Synthesis** (`EvidenceMiddleware`, `StallDetectionMiddleware`, `TodoMiddleware`, `ReflectionMiddleware`, `ReportMiddleware`)

**Architectural Boundaries (`import-linter` enforced in CI):**

- `engram.backend.agents` must not import `engram.backend.app.gateway`, `tui`, or `cli`.
- `engram.backend.agents.memory.schema` and `strategies` must not import `psycopg`, `psycopg_pool`, or `fastapi`.
- Gateway route modules (`config_api`, `memory_api`, `execution_api`, `status_api`, `mcp_api`, `skill_api`, `views`, `auth`, `stream_buffer`, `stream_knobs`) must not directly import `redis`, `psycopg`, or `psycopg_pool`.
- Gateway-first clients (`tui.app`, `tui.cockpit`, `tui.mcp_panel`, `cli.main`, `cli.commands`) must not import `bootstrap` or `stream_service`.

### Gateway HTTP API Field Reference

#### Error Envelope & Status Codes

All HTTP errors return a unified JSON envelope:

```json
{"detail": "human-readable message or validation error list", "code": "error_code"}
```

| Status | Default `code` | Meaning |
|--------|----------------|---------|
| `400` | `invalid_request` | Invalid parameter value, empty required text, invalid `thread_id`, or bad `DELETE /memory/traces` granularity |
| `401` | `unauthorized` | Missing or invalid `Authorization: Bearer <token>` on authenticated endpoints |
| `403` | `forbidden` | Forbidden action |
| `404` | `not_found` | Session, run, report, skill, MCP server, or trace not found |
| `409` | `run_already_active` | Session already has an active run without matching `idempotency_key` (body also includes `"run_id": "<active_run_id>"`) |
| `422` | `validation_error` / `invalid_request` | Request schema validation failure or missing conditional fields (e.g. empty `steer` message, `skill_name`/`pattern`) |
| `501` | `not_implemented` | Operation unsupported by current manager |
| `502` | `mcp_connect_failed` | Newly added MCP server failed to connect or discover tools |
| `503` | `service_unavailable` | Runtime not ready, memory/skill/MCP disabled, backend unavailable, or `GET /sessions/{id}/runs` without `RunStore` |

> **Auth column**: `Public` = no Bearer token required; `Bearer` = requires `Authorization: Bearer <token>` whenever auth is active (non-loopback, container, or loopback with configured token).

#### Health & Config (3 endpoints)

| Method | Path | Auth | Request Query / Body | Response |
|--------|------|------|----------------------|----------|
| `GET` | `/health` | Public | — | `{"status": "ok", "service": "engram-gateway", "instance_id": str, "ready": bool}` |
| `GET` | `/config` | Bearer | — | `{"env_path": str, "values": dict[str, str], "configured_secrets": list[str]}` (secret values are never returned) |
| `PUT` | `/config` | Bearer | Body: `{"updates": dict[str, str]}` | `{"ok": bool, "saved_keys": list[str], "reloaded": list[str], "restart_required": bool, "restart_required_keys": list[str]}` |

#### Sessions, Messages & Runs (7 endpoints)

| Method | Path | Auth | Request Query / Body | Response |
|--------|------|------|----------------------|----------|
| `POST` | `/sessions` | Bearer | Body (optional): `{"user_id": str = "default-user", "thread_id": str \| null = null, "metadata": dict = {}}` | `201`: `SessionResponse` (`{"session_id": str, "thread_id": str, "user_id": str, "created_at": str, "status": str, "metadata": dict}`) |
| `GET` | `/sessions` | Bearer | Query: `user_id: str \| null = null` | `list[SessionResponse]` |
| `GET` | `/sessions/{session_id}` | Bearer | — | `SessionResponse` |
| `PATCH` | `/sessions/{session_id}` | Bearer | Body: `{"title": str}` (non-empty) | `SessionResponse` |
| `DELETE` | `/sessions/{session_id}` | Bearer | — | `204 No Content` (also removes local thread directories and checkpointer thread history) |
| `GET` | `/sessions/{session_id}/messages` | Bearer | — | `list[MessageView]` (`[{"role": str, "content": str, "tool_calls": list[dict], "msg_id": str \| null, "created_at": str \| null}]`) |
| `GET` | `/sessions/{session_id}/runs` | Bearer | — | `list[dict]` (run history records from `RunStore` for the session's `thread_id`) |

#### Execution, Stream & Reports (10 endpoints)

`POST /sessions/{session_id}/chat` and `POST /sessions/{session_id}/research` share `ExecutionRequest`:
- `message: str = ""`, `question: str | null = null` (at least one trimmed non-empty string required)
- `idempotency_key: str | null = null` (re-attaches active run if matching)
- `expert_mode: bool | null = null` (`/chat` defaults to runtime default; `/research` defaults to `true`)
- `provider: str | null = null`, `model: str | null = null`
- `save_artifact: bool | null = null` (`/chat` defaults to `false`; `/research` defaults to `true`)
- `run_id: str | null = null`
- Request runtime knobs: `skill_override: list[str] | null = null`, `max_loop_steps: int \| null = null` (`>= 1`), `reasoning_effort: str | null = null`, `context_window: int \| null = null` (`>= 1`), `subagent_dispatch: dict | null = null`, `specialist_override: str | null = null` (`"pi"` for deterministic `/pi` dispatch)

| Method | Path | Auth | Request Query / Headers / Body | Response |
|--------|------|------|--------------------------------|----------|
| `POST` | `/sessions/{session_id}/chat` | Bearer | Header: `Last-Event-ID`; Body: `ExecutionRequest` | `text/event-stream` (`X-Run-Id` header; see [event-semantics.md](event-semantics.md)) |
| `POST` | `/sessions/{session_id}/research` | Bearer | Header: `Last-Event-ID`; Body: `ExecutionRequest` | `text/event-stream` (`X-Run-Id` header; defaults `expert_mode=true`, `save_artifact=true`) |
| `POST` | `/sessions/{session_id}/cancel` | Bearer | — | `{"cancelled": bool, "session_id": str, "run_id": str \| null, "status": str \| null}` |
| `POST` | `/sessions/{session_id}/steer` | Bearer | Body: `{"message": str}` (non-empty) | `{"queued": true, "session_id": str, "thread_id": str, "run_id": str \| null}` |
| `POST` | `/sessions/{session_id}/report` | Bearer | Body (optional): `{"topic": str \| null = null}` | `{"session_id": str, "thread_id": str, "final_report": str, "artifact_path": str \| null, "title": str, "summary_bullets": list[str], "sections": list[str], "char_count": int, "source_count": int}` |
| `GET` | `/runs/{run_id}/stream` | Bearer | Query: `after_seq: int \| null` (`>= 0`); Header: `Last-Event-ID` | `text/event-stream` (`X-Run-Id` header; emits `buffer_truncated` if cursor evicted or buffer expired) |
| `GET` | `/runs/{run_id}/report` | Bearer | Query: `format: str = "markdown"` (`"markdown"` \| `"json"`) | `text/markdown` (`X-Report-Path` header) or JSON `{"run_id": str, "report": str, "report_path": str}` |
| `GET` | `/runs/{run_id}/events` | Bearer | Query: `limit: int = 200` (`1..2000`), `offset: int = 0` (`>= 0`), `format: str = "json"` (`"json"` \| `"jsonl"`) | JSON `{"run_id": str, "status": str \| null, "events": list[RunEventView]}` or `application/x-ndjson` (`X-Events-Path` header) |
| `GET` | `/runs/{run_id}/events/raw` | Bearer | — | `application/x-ndjson` raw `events.jsonl` text (`X-Events-Path` header) |
| `POST` | `/internal/shutdown` | Bearer | — | `{"shutting_down": bool, "instance_id"?: str \| null, "reason"?: str}` |

#### Status, Capabilities & Multi-Agent (3 endpoints)

| Method | Path | Auth | Request Query / Body | Response |
|--------|------|------|----------------------|----------|
| `GET` | `/status` | Bearer | — | `RuntimeStatus`: `model`, `provider`, `mode` (`"expert"` \| `"lightweight"`), `deployment` (`"docker"` \| `"venv"`), `skills`, `mcp`, `sandbox` (`use`, `timeout`, `enabled`, `healthy`, `reason`, `local_profile`, `workspace_mount`, `workspace_mount_target`, `sandbox_url`), `models` (`[{provider, model, is_default}]`), `context_window` (`int`), `mcp_tool_count` (`int`), `tools` (`[{name, source}]`), `startup_warnings` (`list[str]`), `default_max_loop_steps` (`int`), `reasoning_effort_supported` (`bool \| null`), `multiagent` (`{enabled, specialists, max_concurrent, subagent_tool_groups, expert_only, pi_status}`) |
| `GET` | `/capabilities` | Bearer | Query: `refresh: bool = false` (20s TTL cache) | `DoctorReport.to_dict()` + `"has_broken": bool` |
| `POST` | `/multiagent/pi/install` | Bearer | — | `{"ok": bool, "executable": str \| null, "version": str \| null, "error": str \| null, "enabled": bool, "reason": str}` |

#### Long-Term Memory (7 endpoints)

| Method | Path | Auth | Request Query / Body | Response |
|--------|------|------|----------------------|----------|
| `GET` | `/memory/stats` | Bearer | Query: `user_id: str \| null = null` | `{"hot": int, "cold": int, "active": int, "fading": int, "forgotten": int, "consolidation": int, "total": int, "tiered": bool, "by_type": {"episodic": int, "semantic": int, "procedural": int}}` |
| `GET` | `/memory/recall` | Bearer | Query: `q: str` (required, `min_length=1`), `user_id: str \| null = null`, `top_k: int = 5` (`1..50`), `type: "episodic"\|"semantic"\|"procedural" \| null = null`, `min_strength: float = 0.0` (`0.0..1.0`) | `{"query": str, "count": int, "items": list[MemoryTraceView + {score, similarity, strength}]}` (dry-run, `reinforce=False`) |
| `GET` | `/memory/traces` | Bearer | Query: `user_id`, `q`, `type`, `status` (`"active"`\|`"consolidated"`\|`"fading"`\|`"forgotten"`), `min_strength: float = 0.0`, `forgotten: bool \| null`, `layer` (`"hot"`\|`"cold"`), `limit: int = 100` (`1..500`) | `list[MemoryTraceView]` (`id`, `content`, `type`, `strength`, `decay_rate`, `access_count`, `source`, `created_at`, `last_accessed`, `forgotten`, `layer`, `status`, `consolidated`, `consolidated_from_count`, `importance`) |
| `POST` | `/memory/traces` | Bearer | Body: `{"content": str, "type": "episodic"\|"semantic"\|"procedural" = "episodic", "importance": float = 0.7, "user_id": str = "default-user", "thread_id": str \| null = null}` | `MemoryTraceView` |
| `DELETE` | `/memory/traces` | Bearer | Query: 3 mutually exclusive grains — `trace_id` OR `user_id`+`thread_id` OR `user_id`; plus `preview: bool = false` (no global wipe) | Preview: `{"grain": "trace"\|"thread"\|"user", "preview": true, "count": int, ...}`<br>Delete: `{"grain": ..., "preview": false, "deleted": int, ...}` |
| `POST` | `/memory/consolidate` | Bearer | Body: `{"session_id": str \| null = null, "user_id": str = "default-user", "force": bool = true}` | `{"encoded_count": int, "encoded_ids": list[str], "consolidated": int, "cooled_count": int, "stats": dict}` |
| `POST` | `/memory/save-turns` | Bearer | Body: `{"session_id": str, "turns": int = 1 (1..20), "user_id": str = "default-user"}` | `{"saved_count": int, "saved_ids": list[str], "turns_scanned": int, "stats": dict}` |

#### MCP & Skills (8 endpoints)

| Method | Path | Auth | Request Query / Body | Response |
|--------|------|------|----------------------|----------|
| `GET` | `/mcp/servers` | Bearer | — | `{"enabled": bool, "servers": list[{name, transport, tool_count, health_state, error?}], "mcp_tool_count": int}` |
| `POST` | `/mcp/servers` | Bearer | Body (`McpServerAddRequest`): `name` (`1..128`), `transport` (`"stdio"`\|`"http"`\|`"sse"`, default `"stdio"`), `command`, `args: list[str]`, `env: dict[str, str]`, `url`, `headers: dict[str, str]`, `enabled: bool = true`, `timeout: int = 300`, `connect_timeout: int = 60`, `include_tools: list[str]`, `exclude_tools: list[str]` | `{"added": true, "server": dict \| null, "servers": list[dict], "mcp_tool_count": int}` |
| `DELETE` | `/mcp/servers/{name}` | Bearer | — | `{"removed": true, "name": str, "servers": list[dict], "mcp_tool_count": int}` |
| `POST` | `/mcp/reload` | Bearer | — | `{"reloaded": true, "servers": list[dict], "mcp_tool_count": int}` |
| `GET` | `/skills` | Bearer | Query: `q: str \| null = null` | `{"enabled": bool, "query"?: str, "skills": list[{name, description, source, status?}]}` |
| `GET` | `/skills/info` | Bearer | — | `{"enabled": bool, "items": list[{skill_name, description, origin, enabled, window_selections, effective_rate, applied_rate, completion_rate, fallback_rate, trend}]}` |
| `GET` | `/skills/{name}/info` | Bearer | — | `{"skill_name", "description", "origin", "generation", "allowed_tools", "enabled", "window_selections", "effective_rate", "applied_rate", "completion_rate", "fallback_rate", "trend", "advice", "recent_evolutions", "recent_evals"}` |
| `POST` | `/skills/evolve` | Bearer | Body: `{"mode": "cycle"\|"skill"\|"capture" = "cycle", "skill_name": str \| null = null, "pattern": str \| null = null}` | Cycle: `{"mode": "cycle", "records": list[dict], "processed": int}`<br>Skill/Capture: `{"mode": ..., "skill_name", "evolution_type", "eval_score", "gate_decision", "created_version_id", "accepted", "reason"}` |

### 1. TUI Full-Screen (default)

```bash
engram
```

Textual full-screen dual-state layout — always-welcome view (press `Ctrl+K` anytime to resume existing sessions via `SessionSwitcher`) → conversation view.

| Key | Action |
|-----|--------|
| `Ctrl+E` | Toggle ExpandDrawer (`Report` / `Thought` / `Tools` / `Memory` tabs) |
| `Ctrl+K` | Session switcher (list / resume / rename / delete / new session) |
| `Ctrl+O` | Run timeline and persisted event log |
| `Ctrl+G` | Memory panel (`a` add / `s` consolidate / `d` delete / `c` clear) |
| `Ctrl+U` | Inspector (model, mode, tools, capabilities, context budget) |
| `Ctrl+N` | MCP server management panel |
| `Ctrl+B` | Edit local `.env` settings panel (aligned with `/guide`) |
| `Ctrl+L` | Clear conversation screen |
| `Esc` | Close active overlay or interrupt running task (double-Esc within 3s rolls back) |
| `Ctrl+C` | Quit |
| `Enter` | Send message / command |
| `Ctrl+Enter` / `Alt+Enter` | Insert newline in multi-line input |
| `Drag` / `Shift+Drag` | Select text across welcome view & conversation log (safety-orange highlight) and auto-copy to system clipboard |

### 2. Single Research (non-interactive)

```bash
# Basic
engram run "Analyze AI agent framework trends in 2026"

# Specify thread and run
engram run "question" --thread-id my-thread --run-id my-run

# Lightweight mode
engram run "quick question" --no-expert

# No artifact saved
engram run "question" --no-artifact

# Target remote or containerized gateway
engram run "question" --gateway-url http://127.0.0.1:8000
```

### Launch Arguments

| Arg | Description |
|-----|-------------|
| `--provider <name>` | Force provider (`deepseek` / `openai` / `qwen` / `anthropic` / `gemini` / `zhipu` / `custom`) |
| `--model <name>` | Specify model name |
| `--gateway-url <url>` | Target gateway URL (defaults to `ENGRAM_GATEWAY_URL` or `http://127.0.0.1:8000`) |
| `init [--force]` | Probe host and write `.env` (`--force` backs up `.env` to `.env.bak` first) |
| `doctor [--json]` | Run capability matrix + connectivity probe (`--json` outputs structured JSON) |
| `cli` | Launch traditional scrolling CLI mode |
| `run <question>` | Single research subcommand |
| `--expert` / `--no-expert` | Enable/disable deep research mode for `engram run` (`--expert` is default for `run`) |
| `--thread-id <id>` | Thread ID for `engram run` (default `default-thread`) |
| `--run-id <id>` | Explicit Run ID for `engram run` |
| `--logs-root <path>` | Override local artifact/journal logs root directory |
| `--no-artifact` | Skip saving `final_report.md` artifact |

---

## Commands

Type `/` in TUI or CLI for per-command inline completion and non-insertable Usage hints (such as `<n>` or `[topic]` parameter guides that display without inserting placeholder text).

### Basic

| Command | Description |
|---------|-------------|
| `/help` | Show all commands (mode-aware) and the 10 TUI shortcuts |
| `/guide` | Guided local `.env` setup wizard: enable features step by step (does not modify remote gateways) |
| `/lang [zh\|en]` | Hot-switch UI language between Chinese (`zh`) and English (`en`) |
| `/expand` | TUI local command: toggle/open the `Ctrl+E` ExpandDrawer (`Report` / `Thought` / `Tools` / `Memory`) |
| `/clear` | TUI local command: clear conversation log |
| `/exit` / `/quit` | TUI local command: exit Engram (use `Ctrl+C` in both TUI and CLI) |

### Mode & Budget

| Command | Description |
|---------|-------------|
| `/expert` | Switch to expert mode (deep research), next round |
| `/default` | Switch to default mode (lightweight chat), next round (resets `subagent_policy` to `auto`) |
| `/rounds <n> \| off` | Override max loop steps (`n >= 1`, `off` restores config default) |
| `/effort off\|low\|medium\|high` | Set normalized reasoning effort (`off` restores provider default) |
| `/window <n> \| off` | Override compaction context window in tokens (`n >= 1000`, `off` restores auto) |
| `/report [topic] [--full]` | Generate report summary card (`--full` outputs full Markdown) |

### Multi-Agent (Expert Mode Only)

| Command | Description |
|---------|-------------|
| `/subagent` | Show current subagent concurrency policy (`auto` or `1..5`, max `5`) |
| `/subagent auto` | Restore automatic parallel subagent dispatch policy |
| `/subagent <1..5>` | Set parallel subagent count override (`1` to `5`) for subsequent Expert runs |
| `/subagent <query>` | Immediately dispatch an Expert run with explicit `subagent_dispatch` (`mode="auto"`) |
| `/subagent <1..5> <query>` | Immediately dispatch an Expert run with explicit parallel subagent count (`1..5`) |
| `/pi` | Inspect Gateway-authoritative Pi specialist diagnostics (CLI availability, version, credentials) |
| `/pi <task>` | Deterministically dispatch a coding task directly to the Pi specialist via Gateway (`specialist_override="pi"`) |

### Memory

| Command | Description |
|---------|-------------|
| `/memory` | Show `/memory` subcommand usage |
| `/memory save [n]` | Extract and persist memories from the last `n` turns (default `1`) |
| `/memory consolidate` | Trigger immediate memory encoding, consolidation, and hot-tier cool-down via Gateway |
| `/memory recall <query>` | Dry-run memory retrieval diagnostic (`GET /memory/recall`, `reinforce=False`) |
| `/memory stats` | Show memory trace counts (total, hot/cold tiers, forgotten, consolidation) |

### Model, Tools & Prompts

| Command | Description |
|---------|-------------|
| `/model` | Show current model and configured providers |
| `/model <provider>` | Switch provider, next round |
| `/model <provider> <model>` | Switch provider and model |
| `/tools` | List available tools reported by Gateway |
| `/prompt list` | List local prompt templates (`system` / `user`) |
| `/prompt show <cat/name>` | Show prompt template content |
| `/prompt reload` | Clear prompt cache and reload local `.md` templates |

### Skill

| Command | Description |
|---------|-------------|
| `/skill` | Show `/skill` usage and current override |
| `/skill list [query]` | List active skills or search active + builtin skills by query |
| `/skill info [name]` | Show overview table (all skills) or detailed health & evolution card (single skill) |
| `/skill <name>` | Force-activate skill override |
| `/skill off` | Clear skill override |
| `/skill evolve [<name> \| new [name] <pattern>]` | Run evolution cycle, evolve a specific skill, or capture a new skill pattern |

> Note: Discovering non-core builtin skills uses the agent's `skill_search` tool or `/skill list <query>` (`GET /skills?q=...`).

### MCP

| Command | Description |
|---------|-------------|
| `/mcp` | Show `/mcp` usage |
| `/mcp list` | List loaded MCP servers, transport, tool count, and health state |
| `/mcp reload` | Reload MCP config and reconnect via Gateway |

---

## Skill System

Skills are **research process knowledge bundles** — prompt-level injections, not executable functions. "How to verify a source" is a skill. "Execute a web search" is a tool.

### Three-Layer Architecture

**Layer 1 (Base):**
- `PGSkillStore` — PostgreSQL storage + version DAG + 4 counter metrics
- `SkillSelector` — quality filter + LLM hybrid selection
- `SkillInjectionMiddleware` — `before_model` injection
- `SkillMetricsMiddleware` — `wrap_tool_call` applied marking + `after_agent` attribution

**Layer 2 (Evolution):**
- `MetricMonitor` — triggers when `effective_rate < threshold`
- `CaptureTrigger` — manual capture trigger
- `IVEFocuser` — 5-question diagnosis + deviation evidence
- `LLMMutator` — LLM-driven skill text variation
- `ScoreDeltaGate` — pre/post mutation score gate
- `GitRatchet` — ratchet: auto-rollback on degradation

**Layer 3 (Eval):**
- `SkillJudgmentAnalyzer` — per-skill per-task LLM judgment (applied + deviation)
- `TaskQualityJudge` — 4-dimension scoring (accuracy 0.50 / completeness 0.35 / efficiency 0.05 / depth 0.10)
- `ResponseContractChecker` — contract-aware rule checking
- `RuntimeTracker` — applied-rate trend + `degraded_skills()` rollback signal
- `RegistryEvalBridge` — fail-closed bridge to L2

### Enabling Skills

```env
ENGRAM_SKILL_ENABLED=true
```

Builtin core skills auto-load on startup. User skills go in `skills/` (one subdirectory per skill, containing `SKILL.md`).

### Skill File Format

```markdown
---
name: source-verification
description: Verify source reliability
allowed_tools:
  - web_search
  - browse_page
---

# Source Verification Skill

## When to Use
When you need to verify source credibility...

## How
1. Check source authority
2. Cross-reference multiple sources
3. ...
```

### Selection & Conservative Activation

Engram activates skills conservatively to avoid unnecessary prompt bloat in everyday chat:
1. **Lightweight mode (`/default` / `expert_mode=False`)** — Automatic skill selection and keyword activation suggestions are disabled; skills activate only when explicitly overridden via `/skill <name>` or when the agent calls `skill_search`.
2. **Expert mode (`/expert` / `expert_mode=True`)** — `SkillInjectionMiddleware` deduplicates selection per `run_id` (`_skill_selected_run_id`) so LLM selection runs once per run rather than on every tool-loop turn.
3. **Override + quality filter** — User overrides (`/skill <name>`) are force-included; remaining active skills with `effective_rate < threshold` AND `selections >= min` are pruned.
4. **LLM select (no blind top-3 fallback)** — `SkillSelector` asks the LLM to pick only directly relevant skills (up to `max_inject`, returning `[]` on casual chat). If no LLM is configured or selection fails, only forced overrides are returned—no blind `effective_rate` top-3 fallback.
5. **Word-boundary trigger matching** — `SkillActivationMiddleware` uses word-boundary matching (`(?<![a-z0-9_])keyword(?![a-z0-9_])`) in Expert mode to write non-intrusive `skill_suggestion` hints without mutating the system prompt.

### Evolution

When enabled (`ENGRAM_SKILL_EVOLVE_ENABLED=true`), skills with persistently low `effective_rate` auto-trigger:
1. `IVEFocuser` diagnoses weaknesses (5 questions)
2. `LLMMutator` rewrites skill text
3. `ScoreDeltaGate` ensures mutation scores higher than original
4. `GitRatchet` auto-rollbacks on degradation

Manual trigger: `/skill evolve` (cycle), `/skill evolve <name>`, or `/skill evolve new [name] <pattern>`.

### Evaluation & Visual Cards

When enabled (`ENGRAM_SKILL_EVAL_ENABLED=true`), runs asynchronously after each task:
- `SkillJudgmentAnalyzer` — LLM judges if each skill was applied + records deviation
- `TaskQualityJudge` — 4-dimension weighted scoring
- `ResponseContractChecker` — scans skill text keywords to compile applicable rules, checks response compliance
- `RuntimeTracker` — tracks applied-rate trend, provides degradation signal

View Rich visual overview tables and detailed health cards (with bilingual core skill descriptions and localized health advice): `/skill info` or `/skill info <name>`.

### Builtin Skills

Engram ships with **37** builtin skills across 5 categories:

| Category | Count | Examples |
|----------|-------|----------|
| `core` | 12 | `deep-research`, `source-verification`, `plan`, `spike`, `skill-creator`, `test-driven-development`, `systematic-debugging` |
| `research` | 11 | `arxiv`, `osint-investigation`, `systematic-literature-review`, `research-paper-writing`, `consulting-analysis` |
| `software-development` | 8 | `codebase-inspection`, `github-auth`, `github-issues`, `github-pr-workflow`, `github-repo-management`, `node-inspect-debugger`, `python-debugpy`, `subagent-driven-development` |
| `creative` | 4 | `architecture-diagram`, `chart-visualization`, `concept-diagrams`, `frontend-design` |
| `productivity` | 2 | `code-documentation`, `ppt-generation` |

> Core skills auto-load on startup. Other categories are discoverable on demand via the agent's `skill_search` tool or `/skill list <query>`.

---

## Long-Term Memory

Engram implements a 5-layer long-term memory system. Memory traces use **PostgreSQL cold tier** (`ENGRAM_PG_DSN`), and seamlessly upgrade to a tiered **Redis hot tier + Postgres cold tier** (`TieredMemoryStore`) when `ENGRAM_REDIS_URL` is also configured, with BM25/hybrid retrieval and Ebbinghaus decay (falling back to Markdown `traces.md` only in degraded/unit-test environments).

### Enable

```env
ENGRAM_MEMORY_USE=default
```

### Configuration

| Variable | Description | Default |
|----------|-------------|---------|
| `ENGRAM_MEMORY_USE` | Memory provider (`""` = disabled, `default` = enabled) | `""` |
| `ENGRAM_MEMORY_STORAGE_PATH` | Markdown truth source directory (local fallback) | `.engram/memory` |
| `ENGRAM_MEMORY_ENABLE_RECALL` | `before_model` recall injection | `true` |
| `ENGRAM_MEMORY_ENABLE_EXTRACT` | `after_model` real-time extraction | `false` |
| `ENGRAM_MEMORY_TOKEN_BUDGET` | Recall injection token budget | `2000` |
| `ENGRAM_MEMORY_PHASE2_ENABLED` | L5 auto-consolidation worker | `false` |
| `ENGRAM_MEMORY_PHASE2_TURNS` | Consolidation trigger every N turns | `3` |
| `ENGRAM_REDIS_URL` | Hot-tier Redis URL (also enables crash-resilient consolidation stream) | `""` |
| `ENGRAM_PG_DSN` | Unified PostgreSQL DSN (checkpoints, sessions, runs, memory cold tier, skills, multi-agent) | `""` |
| `ENGRAM_MEMORY_TTL_SECONDS` | Redis hot-tier TTL in seconds (`0` = no expiry) | `86400` |
| `ENGRAM_MEMORY_HOT_MAX_ENTRIES` | Max active traces retained in Redis hot tier before cool-down | `50` |
| `ENGRAM_MEMORY_HOT_MIN_STRENGTH` | Minimum strength threshold in Redis hot tier; weaker traces cool down | `0.35` |
| `ENGRAM_MEMORY_CONNECT_TIMEOUT` | Connection timeout (seconds) for Redis/Postgres memory backends | `3` |
| `ENGRAM_CONSOLIDATION_CLAIM_MIN_IDLE_MS` | Minimum idle ms before `consolidation_worker` reclaims stale pending stream messages | `30000` |
| `ENGRAM_CONSOLIDATION_MAX_RETRIES` | Max retries per consolidation message before moving to `{stream_key}:dlq` | `3` |

### How It Works

1. **Recall (L4) & Live `memory_recall` Event** — Every `before_model`, `MemoryMiddleware` retrieves relevant memories via `HybridRetriever`, injects them as a per-call `HumanMessage` (protecting prompt caching), records `recalled_memories` in state, and emits a `memory_recall` SSE event with `{id, type, score, similarity, strength, content}` for the TUI/CLI and `Ctrl+E` Memory drawer tab.
2. **Diagnostic Recall (`GET /memory/recall` & `/memory recall <q>`)** — Read-only diagnostic retrieval with `reinforce=False` so probing does not inflate access counts or refresh decay strength.
3. **Active Persistence (`save_memory` + `/memory` + `Ctrl+G`)** — Beyond background extraction, the agent can explicitly call the builtin `save_memory(content, memory_type, importance)` tool when you ask it to remember preferences/facts/workflows; users can run `/memory save [n]` or `/memory consolidate` at any time, or manage traces interactively in the TUI `Ctrl+G` Memory panel (`a` add trace, `s` consolidate now, `d` delete selected, `c` clear user partition). All operations run via Gateway endpoints (`POST /memory/traces`, `POST /memory/save-turns`, `POST /memory/consolidate`, `GET /memory/stats`, `GET`/`DELETE /memory/traces`).
4. **Tiered Storage & Cool-Down (`TieredMemoryStore`)** — When both Redis and Postgres are reachable, writes go **cold-first** (Postgres durability truth) then hot (Redis low-latency TTL cache), with outbox-backed pending hot eviction/refresh fencing so hard-deleted traces never resurrect. During consolidation (`cool_hot_tier`), forgotten traces, traces with strength below `ENGRAM_MEMORY_HOT_MIN_STRENGTH` (`0.35`), and excess traces beyond `ENGRAM_MEMORY_HOT_MAX_ENTRIES` (`50`) are evicted from Redis while remaining durable in Postgres.
5. **Consolidation (L5)** — Every N turns (default `3`), `MemoryConsolidationMiddleware` non-blocking submits a task to the consolidation queue:
   - **With Redis (`ENGRAM_REDIS_URL` configured)**: tasks are published to a Redis Stream consumer group (`consolidators`, consumed by `consolidation_worker`) with `XPENDING`/`XCLAIM` crash recovery (`ENGRAM_CONSOLIDATION_CLAIM_MIN_IDLE_MS=30000`) and dead-letter auditing (`{stream_key}:dlq`) after `ENGRAM_CONSOLIDATION_MAX_RETRIES=3`.
   - **Without Redis (in-process `MemoryWorker`)**: tasks run in an in-memory daemon thread queue. Graceful process exit drains queued tasks via `shutdown(timeout=...)`, **but an abnormal process crash loses unconsumed in-memory consolidation tasks**. Configure `ENGRAM_REDIS_URL` when crash-resilient consolidation is required.
6. **Persistence & Consistent Hard Deletion** — Local mode stores traces in `.engram/memory/traces.md` (YAML frontmatter + content, `<!-- trace: {id} -->` separators). Ebbinghaus decay is computed lazily at retrieve time. Explicit hard deletion via `DELETE /memory/traces` (`trace_id`, `user_id`+`thread_id`, or `user_id`, with `preview=true` dry-run) removes matching records consistently across hot (Redis), cold (Postgres), and Markdown layers.

### Observability

- `.engram/memory/traces.md` — local Markdown memory truth source
- Journal events: `memory.encode`, `memory.consolidate`, `memory.reconsolidate`, `memory.associate`, `memory.remove.trace`, `memory.remove.partition`
- Worker actor in operation_log: `worker:{thread_id}:{turn_count}`

---

## Multi-Agent

Engram enables internal self-copies (**Subagent**) and zero-config **Pi** specialist (`ENGRAM_MULTIAGENT_SPECIALISTS=subagent,pi`) out of the box in **Expert** mode (`Default` lightweight mode stays lean without multi-agent overhead), while `codex` and `claude` remain opt-in.

### Default & Opt-In Configuration

By default (`ENGRAM_MULTIAGENT_ENABLED=true`, `ENGRAM_MULTIAGENT_SPECIALISTS=subagent,pi`):

- **`subagent`** (always available in Expert mode): exposes `delegate_to_subagent` with isolated `context_summary` and `success_criteria`, shared parent `sandbox_id` via `state["sandbox"]`, leaf recursion guard (`MAX_SPAWN_DEPTH=1` preventing nested subagent spawning), and parallel fan-out up to `ENGRAM_MULTIAGENT_MAX_CONCURRENT` (default `3`, `/subagent <1..5>` supports up to `5`).
- **`pi`** (enabled by default when CLI + credentials exist, gracefully disabled otherwise): exposes `delegate_to_specialist` / direct `/pi <task>` routing, sharing the active sandbox over an in-process loopback HTTP JSON-RPC bridge (`SpecialistMcpHttpBridge` in `http_mcp_bridge.py`) and `pi-sandbox-bridge` extension. If the `pi` CLI is missing at runtime, install it via `npm install -g @earendil-works/pi-coding-agent --ignore-scripts` or hot-install inside the Gateway via `POST /multiagent/pi/install` (or `ENGRAM_MULTIAGENT_PI_AUTO_INSTALL=true`).
- **Workspace Merge Verification (`verifier.py`)**: `verify_subagent_outputs` / `WorkspaceMergeVerifier` inspects per-subagent isolated workspaces (`<target_root>/sub-*`), checks overlapping edits, builds bounded unified diffs, checks Python syntax/conflict markers, and optionally runs a verification command inside the sandbox.
- **Streaming & Observability**: emits `subagent_start` / `subagent_progress` / `subagent_end` SSE events plus `15s` keepalive heartbeats; live parallel slots render in `#subagent-strip` below the input and `#exec-panel`, compact notices render in `ConversationLog`, full output lands in `Ctrl+E` (`Tools` tab), and `Esc` propagates cancellation.

External platform specialists (`codex`, `claude`) remain opt-in:

```env
ENGRAM_MULTIAGENT_ENABLED=true
ENGRAM_MULTIAGENT_SPECIALISTS=subagent,pi,codex,claude
```

### Configuration

| Variable | Description | Default |
|----------|-------------|---------|
| `ENGRAM_MULTIAGENT_ENABLED` | Multi-agent master switch | `true` |
| `ENGRAM_MULTIAGENT_SPECIALISTS` | Enabled specialists (comma-separated; `none` disables all) | `subagent,pi` |
| `ENGRAM_MULTIAGENT_MAX_CONCURRENT` | Default max concurrent subagents (`/subagent` allows `1..5`) | `3` |
| `ENGRAM_MULTIAGENT_TIMEOUT` | Specialist call timeout (seconds) | `600` |
| `ENGRAM_MULTIAGENT_MAX_STEPS` | Specialist call max steps | `50` |
| `ENGRAM_MULTIAGENT_SUBAGENT_TOOL_GROUPS` | Tool permission groups for subagents | `core` |
| `ENGRAM_MULTIAGENT_SUBAGENT_MAX_STEPS` | Subagent max steps | `20` |
| `ENGRAM_MULTIAGENT_SUBAGENT_TIMEOUT` | Subagent timeout (seconds) | `300` |
| `ENGRAM_MULTIAGENT_PI_AUTO_INSTALL` | Auto-install `pi` CLI if missing | `false` |
| `ENGRAM_MULTIAGENT_PI_PROVIDER` | Explicit Pi provider override | `""` |
| `ENGRAM_MULTIAGENT_PI_API_KEY` | Explicit Pi API key override | `""` |
| `ENGRAM_MULTIAGENT_PI_BASE_URL` | Explicit Pi base URL override | `""` |
| `ENGRAM_MULTIAGENT_PI_MODEL` | Explicit Pi model override | `""` |
| `ENGRAM_MULTIAGENT_PI_THINKING` | Pi thinking level | `medium` |
| `ENGRAM_MULTIAGENT_AUTO_APPROVE` | Auto-approve specialist calls | `true` |
| `ENGRAM_MULTIAGENT_L2_ENABLED` | L2 evolution layer | `false` |
| `ENGRAM_MULTIAGENT_L3_ENABLED` | L3 eval layer | `false` |

### Pi Specialist (own API key, no login)

Pi supports multiple providers — your existing `DEEPSEEK_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `QWEN_API_KEY`, `ZHIPU_API_KEY`, `CUSTOM_*`, or other supported keys (`KIMI_API_KEY`, `MINIMAX_API_KEY`, `OPENROUTER_API_KEY`, `GROQ_API_KEY`, `XAI_API_KEY`, `MISTRAL_API_KEY`, `TOGETHER_API_KEY`, etc.) are automatically detected by `PiCredentialProvider`:

```env
ENGRAM_MULTIAGENT_PI_PROVIDER=deepseek
ENGRAM_MULTIAGENT_PI_API_KEY=sk-your-deepseek-key
```

Install pi CLI: `npm install -g @earendil-works/pi-coding-agent --ignore-scripts` (preinstalled in the Docker image, or install via Gateway `POST /multiagent/pi/install`).

### Codex / Claude Specialists

Require their respective CLI + platform credentials:
- Codex: `npm install -g @openai/codex` → `codex login` → `~/.codex/auth.json` (or `CODEX_AUTH_PATH` / `CODEX_HOME`)
- Claude: `npm install -g @anthropic-ai/claude-code` → `claude` login → `~/.claude/.credentials.json` (or `CLAUDE_CODE_CREDENTIALS_PATH` / `CLAUDE_CODE_OAUTH_TOKEN` / `ANTHROPIC_AUTH_TOKEN`)

> These CLIs are platform-bound (OpenAI / Anthropic). For own API key coding, use the Pi specialist.

### Shared Sandbox

Specialists and subagents share the lead agent's sandbox:
- **Subagent**: `SandboxMiddleware` / `SubagentRuntime` binds and reuses the parent `sandbox_id` (and isolates per-subagent workspaces under `/mnt/engram/user-data/workspace/<subagent_id>`).
- **Specialist (Pi)**: connects to the lead's sandbox via `SpecialistMcpHttpBridge` (`127.0.0.1` loopback HTTP JSON-RPC + Bearer token) and `pi-sandbox-bridge` (with stdio MCP fallback).

---

## Sandbox

### Local Sandbox

Host or container process execution guarded by `LocalSecurityGuard` (fail-closed command allowlist and workspace path containment; arbitrary interpreters, shell variable expansion, and directory escapes are blocked):

```env
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.local.local_sandbox_provider:LocalSandboxProvider
```

**Local Sandbox Profiles & Controls:**

| Variable | Description | Default |
|----------|-------------|---------|
| `ENGRAM_SANDBOX_LOCAL_PROFILE` | `dev` (direct host project path access) or `container` (virtual mount path containment) | `dev` (auto `container` when `ENGRAM_DOCKER=1` or `/.dockerenv`) |
| `ENGRAM_SANDBOX_ALLOW_HOST_BASH` | Allow host `bash` execution (`false` disables command execution) | `true` |
| `ENGRAM_SANDBOX_ALLOWED_COMMANDS` | Comma-separated extra commands appended to the built-in allowlist | `""` |
| `ENGRAM_SANDBOX_BLOCKED_COMMANDS` | Comma-separated blocked commands (takes precedence over allowlist) | `""` |
| `ENGRAM_SANDBOX_WORKSPACE_MOUNT` | Host/container directory mapped into the sandbox workspace | `""` |
| `ENGRAM_SANDBOX_WORKSPACE_MOUNT_TARGET` | Virtual mount path inside the sandbox | `/mnt/engram/project` |
| `ENGRAM_SANDBOX_WORKSPACE_MOUNT_RO` | Mount workspace read-only (`true` / `false`) | `false` |

> Full arbitrary shell execution requires `DockerSandboxProvider` container isolation.

### Docker Sandbox & Sidecar Mode

Container isolation for production:

```env
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.docker.docker_sandbox_provider:DockerSandboxProvider
ENGRAM_SANDBOX_IMAGE=ghcr.io/agent-infra/sandbox:latest
ENGRAM_SANDBOX_PORT=18000
```

Pull the image first (when spawning sibling containers via Docker daemon):
```bash
docker pull ghcr.io/agent-infra/sandbox:latest
```

Or connect `DockerSandboxProvider` to an external/Compose **Sidecar** sandbox service without mounting `docker.sock`:

```env
ENGRAM_SANDBOX_URL=http://sandbox:8080
```

### Windows + WSL2

```env
ENGRAM_SANDBOX_EXECUTOR=wsl
ENGRAM_SANDBOX_WSL_DISTRO=Ubuntu
```

### Features

- **Warm pool** — `ENGRAM_SANDBOX_REPLICAS=3` pre-creates containers at startup
- **Idle destroy** — `ENGRAM_SANDBOX_IDLE_TIMEOUT=600` auto-destroys after 10min idle (`0` disables)
- **Cross-process lock** — concurrent Engram instances don't conflict
- **Path translation** — `LocalPathTranslator` auto-translates host ↔ container paths

---

## MCP Tools

MCP (Model Context Protocol) tools are configured via `.engram/mcp_servers.yaml`.

### Enable

```env
ENGRAM_MCP_ENABLED=true
```

### Config Structure

```yaml
servers:
  freeweb:
    transport: stdio                    # stdio | sse | http
    command: npx
    args: ["-y", "freeweb-mcp@latest"]
    env:                                # env passed to subprocess
      # GITHUB_TOKEN: ${GITHUB_TOKEN}  # ${VAR} interpolates from host env
    enabled: true
    timeout: 300                        # per-call timeout (seconds)
    connect_timeout: 60                 # connection timeout (seconds)
    tools:
      include: []                       # whitelist (empty = all)
      exclude: ["search_and_browse"]    # blacklist

# Fallback chains: former fails → latter backs up
fallback_chains:
  web_search:
    - freeweb:web_search
    - builtin:ddg_search
  browse_page:
    - freeweb:browse_page
    - builtin:read_snapshot

# Core tools (loaded at startup)
core_tools:
  - web_search
  - browse_page

# Tool metadata (for externalization thresholds)
tool_metadata:
  web_search:
    typical_output_tokens: 800
    source: mcp
```

### Reload & Security Guards

```
/mcp reload
```

`/mcp` and `/mcp reload` (and the `Ctrl+N` TUI MCP panel) manage servers through the gateway (`GET`/`POST /mcp/servers`, `DELETE /mcp/servers/{name}`, `POST /mcp/reload`). Three built-in security guards protect MCP execution (`engram/backend/agents/mcp/guards/`):
- `CredentialSanitizer` (`credential_sanitizer.py`): redacts sensitive headers, environment variables, and CLI arguments before persisting `.engram/mcp_servers.yaml`, writing logs, or returning errors to the LLM.
- `EnvFilter` (`env_filter.py`): allowlists safe OS environment variables (`PATH`, `HOME`, `LANG`, `XDG_*`, Windows system vars) plus explicitly configured `env` so host secrets are not leaked to stdio subprocesses.
- `DescriptionScanner` (`description_scanner.py`): scans tool descriptions before registration to reject prompt-injection patterns.

---

## Model & Provider Switching

### Routing Chain

`FallbackChatModel` constructs role-based chains (`MODEL_ROUTES` in `provider_config.py`). On transient failures, it auto-degrades to the next configured provider, with `deepseek` at the chain tail whenever available:

```text
researcher: [openai, qwen, anthropic, gemini, deepseek]
reporter:   [qwen, deepseek]
reflection: [deepseek]
```

### Switch at Launch

```bash
engram --provider openai
engram --provider qwen --model qwen-max
```

### Switch at Runtime

```
/model                    # show current
/model openai             # switch, next round
/model openai gpt-4.1     # switch + specify model
```

### Supported Providers

| Provider | Default Model | Default Window | Required Env Keys / Notes |
|----------|---------------|----------------|---------------------------|
| `deepseek` | `deepseek-v4-flash` | `200,000` (200K) | `DEEPSEEK_API_KEY` (default provider & fallback tail) |
| `openai` | `gpt-4.1-mini` | `128,000` (128K) | `OPENAI_API_KEY` |
| `qwen` | `qwen-plus` | `131,072` (131K) | `QWEN_API_KEY` |
| `anthropic` | `claude-sonnet-4-20250514` | `200,000` (200K) | `ANTHROPIC_API_KEY` (requires `pip install -e ".[anthropic]"`) |
| `gemini` | `gemini-2.0-flash` | `1,000,000` (1M) | `GEMINI_API_KEY` (requires `pip install -e ".[gemini]"`) |
| `zhipu` | `glm-4-plus` | `131,072` (131K) | `ZHIPU_API_KEY` |
| `custom` | `""` | `128,000` (128K) | All 3 required: `CUSTOM_API_KEY`, `CUSTOM_BASE_URL`, `CUSTOM_MODEL` |

---

## Docker Deployment

Engram ships with a `Dockerfile` + `docker-compose.yml` for one-command deployment.

### Quick Start

```bash
# 1. Initialize .env (auto-generates ENGRAM_GATEWAY_AUTH_TOKEN and writes API keys + ENGRAM_PG_DSN)
engram init

# 2. Start Gateway + Postgres + Redis + Consolidation Worker
docker compose up -d

# 3. Verify connectivity and gateway token configuration
engram doctor

# 4. Launch from host TUI/CLI (automatically reads ENGRAM_GATEWAY_AUTH_TOKEN from .env)
engram

# 5. Or run an interactive agent container directly
docker compose run --rm agent
docker compose run --rm agent run "Analyze AI agent trends 2026"
```

> **Token consistency note:** `gateway` binds `0.0.0.0:8000` inside the container under fail-closed auth; if `ENGRAM_GATEWAY_AUTH_TOKEN` is empty, every endpoint except `GET /health` returns `401`. `engram init` automatically generates and persists this token in root `.env` so host terminals and containers share the same credential. After changing the token in `.env`, run `docker compose up -d --force-recreate gateway`.

### What's Inside the Image (`Dockerfile`)

- `python:3.12-slim` + project dependencies (`pip install --no-cache-dir -e ".[dev,docker]"`)
- **Node.js 24** + preinstalled global `@earendil-works/pi-coding-agent` (for MCP stdio servers and Pi coding specialist)
- Default container env: `ENGRAM_DOCKER=1`, `ENGRAM_MEMORY_USE=default`, `ENGRAM_MEMORY_PHASE2_ENABLED=true`, `ENGRAM_MULTIAGENT_ENABLED=true`, `ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.local.local_sandbox_provider:LocalSandboxProvider`, `ENGRAM_SANDBOX_LOCAL_PROFILE=container`

### Sandbox in Docker (`docker-compose.yml`)

- **Default (`LocalSandboxProvider` `container` profile)**: `docker-compose.yml` defaults `ENGRAM_SANDBOX_USE` to `LocalSandboxProvider` with `ENGRAM_SANDBOX_LOCAL_PROFILE=container`, mounting `${ENGRAM_HOST_WORKSPACE:-.}:/app/project` and mapping it virtually to `/mnt/engram/project` (no `docker.sock` required).
- **Sidecar mode (`sandbox-sidecar` profile, no `docker.sock`)**: start the dedicated `ghcr.io/agent-infra/sandbox:latest` sidecar container and point the gateway to it:
  ```bash
  docker compose --profile sandbox-sidecar up -d
  ```
  ```env
  ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.docker.docker_sandbox_provider:DockerSandboxProvider
  ENGRAM_SANDBOX_URL=http://sandbox:8080
  ```
- **Docker daemon socket mode (optional)**: mount `/var/run/docker.sock:/var/run/docker.sock` on `gateway`/`agent` and set `ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.docker.docker_sandbox_provider:DockerSandboxProvider` (or override `ENGRAM_GATEWAY_SANDBOX_USE` when isolating gateway vs host `.env`).

### Data Persistence

| Host path | Container path | Content |
|-----------|---------------|---------|
| `./.engram/` | `/app/.engram/` | DB, logs, artifacts, memory traces, MCP config, Postgres/Redis data |
| `./skills/` | `/app/skills/` | User-uploaded skills |
| `./.env` | `/app/.env` | Environment config (`PUT /config` & `Ctrl+B` write back) |
| `${ENGRAM_HOST_WORKSPACE:-.}` | `/app/project` | Host workspace mapped to `/mnt/engram/project` in container profile |

### Common Commands

```bash
# Start gateway + postgres + redis + consolidation worker
docker compose up -d

# Start with isolated sandbox sidecar
docker compose --profile sandbox-sidecar up -d

# TUI mode (containerized agent service)
docker compose run --rm agent

# Single research
docker compose run --rm agent run "your question"

# Rebuild after code changes
docker compose up -d --build
```

---

## Configuration Scenarios

### Scenario 1: Lightweight Chat (minimal)

```env
DEEPSEEK_API_KEY=sk-xxx
ENGRAM_SKILL_ENABLED=false
ENGRAM_MCP_ENABLED=false
ENGRAM_SANDBOX_USE=
ENGRAM_MEMORY_USE=
ENGRAM_MULTIAGENT_ENABLED=false
```

Then `/default` for lightweight mode. No sandbox, no skills, no memory — pure LLM chat.

### Scenario 2: Full Power (all features)

```env
DEEPSEEK_API_KEY=sk-xxx

# Memory (L4 recall + L5 auto-consolidation)
ENGRAM_MEMORY_USE=default
ENGRAM_MEMORY_PHASE2_ENABLED=true
ENGRAM_MEMORY_PHASE2_TURNS=3

# Skill (L1 base + L2 evolution + L3 eval)
ENGRAM_SKILL_ENABLED=true
ENGRAM_SKILL_EVOLVE_ENABLED=true
ENGRAM_SKILL_EVAL_ENABLED=true
ENGRAM_SKILL_MAX_INJECT=15

# Multi-Agent (subagent + pi + L2/L3)
ENGRAM_MULTIAGENT_ENABLED=true
ENGRAM_MULTIAGENT_SPECIALISTS=subagent,pi
ENGRAM_MULTIAGENT_L2_ENABLED=true
ENGRAM_MULTIAGENT_L3_ENABLED=true

# Pi specialist (own DeepSeek key, no login)
ENGRAM_MULTIAGENT_PI_PROVIDER=deepseek
ENGRAM_MULTIAGENT_PI_API_KEY=sk-xxx

# Docker sandbox
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.docker.docker_sandbox_provider:DockerSandboxProvider
ENGRAM_SANDBOX_IMAGE=ghcr.io/agent-infra/sandbox:latest
ENGRAM_SANDBOX_EXECUTOR=wsl              # Windows + WSL2

# MCP tools
ENGRAM_MCP_ENABLED=true
```

### Scenario 3: Development (local sandbox, no Docker)

```env
DEEPSEEK_API_KEY=sk-xxx
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.local.local_sandbox_provider:LocalSandboxProvider
ENGRAM_SANDBOX_LOCAL_PROFILE=dev
ENGRAM_SKILL_ENABLED=true
ENGRAM_MEMORY_USE=default
ENGRAM_MULTIAGENT_ENABLED=true
```

### Scenario 4: Coding Agent (pi specialist focus)

```env
DEEPSEEK_API_KEY=sk-xxx

# Pi specialist with DeepSeek
ENGRAM_MULTIAGENT_ENABLED=true
ENGRAM_MULTIAGENT_SPECIALISTS=subagent,pi
ENGRAM_MULTIAGENT_PI_PROVIDER=deepseek
ENGRAM_MULTIAGENT_PI_API_KEY=sk-xxx

# Sandbox for code execution
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.docker.docker_sandbox_provider:DockerSandboxProvider

# Skill for coding
ENGRAM_SKILL_ENABLED=true
ENGRAM_SKILL_MAX_INJECT=15
```

---

## Usage Tips

### Memory System

**Observe memory in action:**
- `.engram/memory/traces.md` — local Markdown memory traces (truth source when Redis/PG are not set)
- Journal events in `.engram/logs/threads/<thread_id>/runs/<run_id>/events.jsonl` — `memory.encode`, `memory.consolidate`, `memory.reconsolidate`
- Worker actor in operation_log: `worker:{thread_id}:{turn_count}`
- `/memory recall <query>` — verify recall scores without modifying access counts

**Tune consolidation frequency:**
```env
# More frequent (every 5 turns — faster memory building, more LLM cost)
ENGRAM_MEMORY_PHASE2_TURNS=5

# Less frequent (every 20 turns — slower, cheaper)
ENGRAM_MEMORY_PHASE2_TURNS=20
```

**Memory doesn't appear?**
1. Check `ENGRAM_MEMORY_USE=default` in `.env`
2. Check `.engram/memory/traces.md` (local) or `/memory stats` via Gateway
3. First N turns: no consolidation yet (worker triggers at turn N)
4. Recall needs existing traces — empty store = no recall

### Multi-Agent

**Subagent delegation (Expert mode):**
- Activated automatically in **Expert** mode when `ENGRAM_MULTIAGENT_ENABLED=true` (`Default` lightweight mode keeps prompt/tools lean without `delegate_to_subagent`)
- Agent calls `delegate_to_subagent(goal=..., context_summary=..., success_criteria=...)` and fans out parallel subagents up to `ENGRAM_MULTIAGENT_MAX_CONCURRENT` (`3` by default; `/subagent <1..5>` overrides up to `5`)
- Live subagent activity streams to `#subagent-strip` and `#exec-panel` (with `15s` keepalive heartbeats), compact start/end cards render in `ConversationLog`, full output appears in the `Ctrl+E` drawer (`Tools` tab), `Esc` propagates cancellation, and `Ctrl+U` / `Ctrl+B` inspect and configure multi-agent settings

**Using the Pi Specialist (`/pi` or `delegate_to_specialist`):**
1. Ensure `pi` is in `ENGRAM_MULTIAGENT_SPECIALISTS` (included in default `subagent,pi`)
2. Ensure `pi` CLI is installed (`pi --version`, or `npm install -g @earendil-works/pi-coding-agent --ignore-scripts`, or Gateway `POST /multiagent/pi/install`)
3. API key available: `DEEPSEEK_API_KEY` (or another supported key) in `.env`, or explicit `ENGRAM_MULTIAGENT_PI_API_KEY`
4. Use `/pi <task>` in Expert mode for deterministic direct dispatch, or let the agent invoke `delegate_to_specialist`

**Subagent vs Specialist:**
- **Subagent** = Engram self-copy (same LLM, isolated `context_summary` + `success_criteria`, shared sandbox, `core` tool group by default, `MAX_SPAWN_DEPTH=1` leaf-only) — enabled by default in Expert mode
- **Specialist** = External CLI agent (`pi` by default when available; `codex`/`claude` opt-in via `ENGRAM_MULTIAGENT_SPECIALISTS`, own LLM, shared sandbox via `SpecialistMcpHttpBridge`)

### Skill System

**Only core skills loaded?**
- By design: only `builtin_skills/core/` auto-loads at startup (12 skills)
- Other categories (research/creative/software-development/productivity) are discoverable on demand via the agent's `skill_search` tool or `/skill list <query>`
- Place custom skills as `skills/<name>/SKILL.md` and run `/skill list` or `/skill info <name>`

**Skill search returns empty?**
- Skill names/descriptions are in English — search with English keywords
- `skill_search("frontend")` → finds `frontend-design` ✅
- `skill_search("前端")` → no match ❌ (substring match, no cross-language)

**Increase skill injection:**
```env
ENGRAM_SKILL_MAX_INJECT=15  # default 3, increase for more skills per turn
```

### Sandbox

**Windows + WSL2 Docker:**
```env
ENGRAM_SANDBOX_EXECUTOR=wsl
ENGRAM_SANDBOX_WSL_DISTRO=Ubuntu
```

**Sandbox directory is empty?**
- Agent must write to `/mnt/engram/user-data/` (or configured `ENGRAM_SANDBOX_WORKSPACE_MOUNT_TARGET`, default `/mnt/engram/project`)
- Files outside mount area (e.g. `/tmp`) are lost when container is destroyed (`--rm`)
- Check `.engram/sandbox/aio_docker/<sandbox_id>/` on host for persisted user-data files
- Check `.engram/outputs/` for extracted artifacts (via `present_files` tool)

**Idle timeout:**
```env
ENGRAM_SANDBOX_IDLE_TIMEOUT=600   # 10 min (default)
ENGRAM_SANDBOX_IDLE_TIMEOUT=0     # never auto-destroy
```

---

## TUI Guide

Engram's TUI uses an **Industrial Brutalism** visual language (`#0E0F10` carbon background, `#17191C` concrete surfaces, `#EA580C` / `#F97316` safety orange accents, sharp 90° borders, zero CSS transitions, and a pure-character Industrial Stencil `ENGRAM` logo).

### Welcome View (Always-Welcome Startup)

Every launch opens in Welcome View with the centered stencil logo, subtitle (`version · mode · model`), centered `#welcome-input` (automatically focused so typing + `Enter` immediately starts a new conversation), and tip bar. Press `Ctrl+K` at any time to open `SessionSwitcher` and resume existing Gateway sessions without auto-jumping past the welcome screen.

### Conversation View

- **SpecHeader**: 2-row telemetry header — left displays the current session title only; right shows `[ONLINE]`/`[RECONNECTING]`/`[OFFLINE]` status, mode (`[DEFAULT]`/`[EXPERT]`), locale (`[ZH]`/`[EN]`), and cockpit shortcut badges.
- **Left log (`ConversationLog`)**: User messages (safety-orange left-bar cards), assistant answers (Markdown), uniform amber-highlighted runtime tool lines, Thought fold rows (`+ Thought: 120ms`), `memory_recall` compact summary rows (e.g. `◈ Recall (N) · top 0.85 · ... (Ctrl+E)`), subagent/Pi left-bar cards, and compact `/report` summary cards.
- **Live execution panel (`#exec-panel`)**: Displays live `Round X/Y · thinking…` progress, active tool name, elapsed timer, and `Esc cancel` hint while a run is active.
- **Live parallel `#subagent-strip`**: Appears directly above the input area whenever subagents or Pi specialists are running, showing concurrent slot progress (`sub-xxxx` / `pi-xxxx`, nested `parent → child` hierarchy, step/elapsed timer).
- **ExpandDrawer (`Ctrl+E` / `/expand`)**: Non-blocking bottom drawer inside `#main-col` with 4 switchable tabs — **`Report`** (latest `/report` full Markdown), **`Thought`** (collapsed + live streaming reasoning blocks), **`Tools`** (full tool, subagent, and Pi outputs), and **`Memory`** (live `recalled_memories` cards with type, score, similarity, and strength).
- **Bottom input box**: Concrete surface + heavy safety-orange left bar, per-command inline completion & non-insertable Usage hints, and `Build · model` info line.
- **Status bar**: Left: running spinner / `Round X/Y · running`. Right: token usage & `[/help]`.
- **Right SidePanel** (wide screens ≥160 cols): Hardware spec sheet showing `01 // GATEWAY`, `02 // CONTEXT`, `03 // SANDBOX`, and `04 // MCP`.

### Bilingual Hot-Switch & Unified Settings

- Run `/lang` (or `/lang zh` / `/lang en`) at any time to hot-switch the welcome view, `SpecHeader`, `StatusBar`, `SidePanel`, `ExpandDrawer`, and command descriptions without restarting, while persisting `ENGRAM_LOCALE` to `.env`.
- Press `Ctrl+B` to open the unified `.env` Settings panel (aligned with `/guide` fields for LLM providers, Tavily, Skill, MCP, Sandbox, Multi-Agent, and Long-Term Memory + Redis/Postgres tiers).
- Press `Ctrl+G` to inspect and manage memory traces with `[HOT]` / `[COLD]` tier tags (`a` add, `s` consolidate, `d` delete, `c` clear partition).

### Thought & Detail Inspection

Reasoning tokens fold into a summary line (`+ Thought: 120ms`) in `ConversationLog`. Use **`Ctrl+E`** (or **`/expand`**) to open `ExpandDrawer` and inspect the **`Thought`** tab (including live streaming reasoning), **`Tools`** tab, **`Memory`** tab, or **`Report`** tab without blocking input.

### Copy

Both direct drag and `Shift+drag` select text across the welcome view & conversation log (highlighted in safety orange) and automatically copy to the system clipboard (native OS clipboard + OSC 52, alongside terminal-native selection). Press `Esc` to clear the active selection.

### Research Cockpit Shortcuts

| Key | Action |
|---|---|
| `Ctrl+E` | Toggle ExpandDrawer (`Report` / `Thought` / `Tools` / `Memory` tabs) |
| `Ctrl+K` | Session switcher — gateway session list + new session (fresh thread) |
| `Ctrl+O` | Run timeline — run history + persisted event log |
| `Ctrl+G` | Memory panel — stats + traces (`a` add / `s` consolidate / `d` delete / `c` clear) |
| `Ctrl+U` | Inspector — model/mode/capabilities + context budget + multiagent status |
| `Ctrl+N` | MCP panel |
| `Ctrl+B` | Settings panel (local `.env`, aligned with `/guide`) |
| `Ctrl+L` | Clear screen |
| `Esc` | Close any overlay (works even while an input has focus) / interrupt a run |
| `Ctrl+C` | Quit |

All TUI conversation streams, steer injections (`/sessions/{id}/steer`), cancellations (`Esc` → `/sessions/{id}/cancel`), MCP operations, and cockpit panels run through the unified Gateway (`--gateway-url` / `ENGRAM_GATEWAY_URL`, default `http://127.0.0.1:8000` managed by `GatewaySupervisor` in local mode, or Bearer-authenticated via `ENGRAM_GATEWAY_AUTH_TOKEN` in remote mode). `/help` prints the same 10-shortcut table — keep them in sync with `engram/backend/app/tui/app.py` when bindings change.

---

## Development & Quality Gates

CI (`.github/workflows/ci.yml`) enforces the following checks on `engram/backend` and repository configuration:

```bash
# 1. Lint
python -m ruff check engram/backend

# 2. Static type check (4 guarded packages)
python -m mypy \
  engram/backend/app/gateway \
  engram/backend/agents/memory/adapters \
  engram/backend/agents/sandbox/guards \
  engram/backend/agents/mcp/guards

# 3. Architectural boundary contracts (4 import-linter contracts in pyproject.toml)
lint-imports

# 4. Configuration reference & .env.example sync check
python -m engram.backend.app.cli.config_scanner --check
# Regenerate docs/configuration.md after adding/modifying env var reads:
python -m engram.backend.app.cli.config_scanner

# 5. Full test suite (ignoring Stage 5/6 live Docker sandbox integration tests)
python -m pytest engram/backend/tests/ -q \
  --ignore=engram/backend/tests/v1/unit/sandbox/test_stage5_integration.py \
  --ignore=engram/backend/tests/v1/unit/sandbox/test_stage6_integration.py
```

---

## Troubleshooting

### `api_key is empty for provider: deepseek`

`.env` has empty `DEEPSEEK_API_KEY`. Configure at least one provider's API key.

### `no available provider for role: researcher`

No provider has a non-empty API key. Check `.env`.

### Skill module not loaded

1. `ENGRAM_SKILL_ENABLED=true` in `.env`
2. `skills/` directory exists with skill files (or `ENGRAM_SKILL_INCLUDE_BUILTIN=true`)
3. Launch from project root (`engram`, not `cd engram/backend && python ...`)

### MCP tools not showing

1. `ENGRAM_MCP_ENABLED=true`
2. Server `enabled: true` in `.engram/mcp_servers.yaml`
3. `command` is executable (e.g. `npx` requires Node.js)
4. `/mcp list` to check status, `/mcp reload` to retry

### Docker sandbox fails to start

1. Docker daemon running: `docker info` (or use `ENGRAM_SANDBOX_URL` Sidecar mode)
2. Image pulled: `docker pull ghcr.io/agent-infra/sandbox:latest`
3. Windows + WSL2: `ENGRAM_SANDBOX_EXECUTOR=wsl`
4. Port not occupied: adjust `ENGRAM_SANDBOX_PORT` (default `18000`)

### Context overflow in long conversations

Engram has context governance (`DefaultStrategy`) for auto-externalization and compaction. If issues persist:
1. `Ctrl+L` to clear the screen
2. Check `current_tokens` in status bar or `/window <n>`
3. Expert mode has more aggressive governance

---

## FAQ

**Q: Do I have to use DeepSeek?**

A: No. DeepSeek is the default and serves as the fallback chain tail. You can use only OpenAI, Qwen, Anthropic, Gemini, Zhipu, or a `custom` OpenAI-compatible endpoint. However, configuring DeepSeek as a fallback is recommended — it's affordable and stable.

**Q: What's the difference between Skills and MCP tools?**

A: Skills are "research process knowledge" (know how) — prompt-level injections, not executable. MCP tools are "external capabilities" (do something) — function calls, executable. "How to verify a source" is a skill. "Execute a web search" is a tool.

**Q: Will skill evolution modify my skill files?**

A: Yes. When Layer 2 is enabled, `LLMMutator` varies skill text and creates new versions (version DAG). `GitRatchet` ensures auto-rollback on degradation. All changes are recorded in PostgreSQL — run `/skill info <name>` to view recent evolutions and health metrics.

**Q: How to disable all advanced features for simple chat?**

A:
```env
ENGRAM_SKILL_ENABLED=false
ENGRAM_MCP_ENABLED=false
ENGRAM_SANDBOX_USE=
ENGRAM_MEMORY_USE=
ENGRAM_MULTIAGENT_ENABLED=false
```
Then `/default` for lightweight mode.

**Q: How to write my own skill?**

A: Create a subdirectory under `skills/` with a `SKILL.md` (frontmatter + body). Restart Engram or run `/skill list`. See [Skill System](#skill-system).

**Q: How to run tests?**

A:
```bash
# CI test suite (excluding live Docker sandbox Stage 5/6 integration)
python -m pytest engram/backend/tests/ -q \
  --ignore=engram/backend/tests/v1/unit/sandbox/test_stage5_integration.py \
  --ignore=engram/backend/tests/v1/unit/sandbox/test_stage6_integration.py

# Skill module only
python -m pytest engram/backend/tests/v1/unit/skill/ -q

# SSE event semantics contract test
python -m pytest engram/backend/tests/v1/unit/gateway/test_event_semantics.py -q
```

---

<div align="center">

<sub>Questions? Open an issue.</sub>

</div>
