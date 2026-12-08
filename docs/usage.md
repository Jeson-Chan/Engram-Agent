# Engram — Usage Guide

> Complete guide for installing, configuring, and operating Engram.
>
> **Languages:** [English](usage.md) · [简体中文](usage.zh-CN.md)

---

## Table of Contents

- [Requirements](#requirements)
- [Installation](#installation)
- [Configuration](#configuration)
- [Launch Modes](#launch-modes)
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
- [Troubleshooting](#troubleshooting)
- [FAQ](#faq)

---

## Requirements

| Item | Requirement |
|------|-------------|
| Python | 3.12+ |
| OS | Windows / Linux / macOS |
| LLM API Key | At least one: DeepSeek (default) / OpenAI / Qwen |
| Docker | Only for Docker sandbox mode |
| Node.js | Only for MCP stdio servers (e.g. freeweb-mcp) |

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
# Base + dev tools (pytest)
pip install -e ".[dev]"

# With Docker sandbox support
pip install -e ".[docker]"
```

### 4. Configure

```bash
cp .env.example .env
```

Edit `.env` — fill in at least one API key:

```env
DEEPSEEK_API_KEY=sk-your-key-here
```

### 5. Verify

```bash
engram
```

You should see the Engram ASCII logo and welcome screen.

---

## Configuration

The complete, always-current variable list — name, default, reading module,
purpose — is generated from the code into **[configuration.md](configuration.md)**.
CI fails if the document or `.env.example` drifts from the code.

```bash
engram init     # probe the host, ask for keys + MCP/sandbox consent, write explicit .env
engram doctor   # capability matrix (on / off / broken) + connectivity
```

`engram init` asks for an LLM key, an optional Tavily key, and two
power-granting questions (MCP, sandbox). Both stay **off** unless you say
yes. Read-only features (memory, skills) are enabled from probe
results. Docker compose injects every DSN (`ENGRAM_CHECKPOINT_DSN`,
`ENGRAM_REDIS_URL`, `ENGRAM_MEMORY_PG_DSN`); keep
them out of `.env`.

### Enabling the sandbox (power-granting)

**Local sandbox (host process, no isolation):**
```env
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.local.local_sandbox_provider:LocalSandboxProvider
```

**Docker sandbox (container isolation):**
```env
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.docker.docker_sandbox_provider:DockerSandboxProvider
```

> Docker mode: pull the image first — `docker pull all-in-one-sandbox:latest`
>
> Windows + WSL2 Docker: set `ENGRAM_SANDBOX_EXECUTOR=wsl`

### Enabling MCP (power-granting)

```env
ENGRAM_MCP_ENABLED=true
```

Servers are declared in `.engram/mcp_servers.yaml` (see [MCP Tools](#mcp-tools)).
`engram doctor` reports `broken` and names the missing path if the switch is
on but the file is absent.

---

## Launch Modes

All launch modes (`engram`, `engram cli`, `engram run`) use the **Gateway-First** execution surface (`engram/backend/app/gateway/`):
- **Local mode** (loopback URL, default `http://127.0.0.1:8000`): `GatewaySupervisor` transparently starts, health-checks, and manages a loopback gateway with an auto-generated 256-bit Bearer token (`.engram/gateway.runtime.json`), shutting it down when all clients exit.
- **Remote mode** (`--gateway-url <url>` or `ENGRAM_GATEWAY_URL` pointing to a non-loopback host, e.g. `https://gateway.example.com:8000` or in-container `http://gateway:8000`): connects directly with `ENGRAM_GATEWAY_AUTH_TOKEN` (`Authorization: Bearer <token>`), skipping local `.env` and the first-run wizard. (When connecting from the host to a local container mapped on `127.0.0.1:8000`, the loopback URL still reuses the running container gateway with `ENGRAM_GATEWAY_AUTH_TOKEN`.) Non-loopback and container gateways enforce **fail-closed** auth (returning `401` on all endpoints except `GET /health` when the token is missing or invalid).

Core gateway endpoints:
- Execution & SSE: `POST /sessions/{id}/chat`, `/research`, `/cancel`, `/steer`, `/report`, `GET /sessions/{id}/messages`, `GET /runs/{run_id}/report`, `GET /runs/{run_id}/stream` (SSE with `Last-Event-ID` resume)
- Sessions & Status: `/sessions`, `/sessions/{id}/runs`, `/runs/{run_id}/events`, `/status`, `/capabilities`, `/health`
- MCP, Skills & Memory: `/mcp/servers` (`GET`/`POST`), `DELETE /mcp/servers/{name}`, `POST /mcp/reload`, `/skills`, `/skills/info`, `/skills/{name}/info`, `/skills/evolve`, `/memory/stats`, `/memory/traces` (`GET`/`POST`/`DELETE`), `POST /memory/save-turns`, `POST /memory/consolidate`

### 1. TUI Full-Screen (default)

```bash
engram
```

Textual full-screen dual-state layout — always-welcome view (press `Ctrl+K` anytime to resume existing sessions via `SessionSwitcher`) → conversation view.

| Key | Action |
|-----|--------|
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

### 2. CLI Scrolling

```bash
engram cli
```

Traditional `prompt_toolkit` + `rich` scrolling mode. Slash-command completion + bottom toolbar.

### 3. Single Research (non-interactive)

```bash
# Basic
engram run "Analyze AI agent framework trends in 2026"

# Specify thread and run
engram run "question" --thread-id my-thread --run-id my-run

# Lightweight mode
engram run "quick question" --no-expert

# No artifact saved
engram run "question" --no-artifact
```

### Launch Arguments

| Arg | Description |
|-----|-------------|
| `--provider <name>` | Force provider (`deepseek` / `openai` / `qwen`) |
| `--model <name>` | Specify model name |
| `run <question>` | Single research subcommand |
| `--expert` / `--no-expert` | Enable/disable deep research mode |
| `--thread-id <id>` | Thread ID |
| `--run-id <id>` | Run ID |
| `--logs-root <path>` | Logs root directory |
| `--no-artifact` | Don't save artifact |
| `--gateway-url <url>` | Target gateway URL (defaults to `ENGRAM_GATEWAY_URL` or `http://127.0.0.1:8000`) |

---

## Commands

Type `/` in TUI or CLI for per-command inline completion and non-insertable Usage hints (such as `<n>` or `[topic]` parameter guides that display without inserting placeholder text).

### Basic

| Command | Description |
|---------|-------------|
| `/help` | Show all commands and TUI shortcuts |
| `/guide` | Guided local `.env` setup wizard: enable features step by step |
| `/lang [zh\|en]` | Hot-switch UI language between Chinese (`zh`) and English (`en`) |
| `/expand` | Expand last round's Thought + tool results (or expand latest `/report` summary) |
| `/thinking on\|off` | Toggle Thought fold display |
| `/clear` | Clear conversation log in TUI |
| `/exit` / `/quit` | Exit Engram |

### Mode & Budget

| Command | Description |
|---------|-------------|
| `/expert` | Switch to expert mode (deep research), next round |
| `/default` | Switch to default mode (lightweight chat), next round |
| `/rounds <n> \| off` | Override max loop steps (`n >= 1`, `off` restores config default) |
| `/effort off\|low\|medium\|high` | Set normalized reasoning effort (`off` restores provider default) |
| `/window <n> \| off` | Override compaction context window in tokens (`n >= 1000`, `off` restores auto) |
| `/report [topic] [--full]` | Generate report summary card (`--full` outputs full Markdown) |

### Memory

| Command | Description |
|---------|-------------|
| `/memory` | Show `/memory` subcommand usage |
| `/memory save [n]` | Extract and persist memories from the last `n` turns (default `1`) |
| `/memory consolidate` | Trigger immediate memory encoding & consolidation via Gateway |
| `/memory stats` | Show memory trace counts (total, hot/cold tiers, forgotten, consolidation) |

### Model & Tools

| Command | Description |
|---------|-------------|
| `/model` | Show current model and configured providers |
| `/model <provider>` | Switch provider, next round |
| `/model <provider> <model>` | Switch provider and model |
| `/tools` | List available tools |
| `/thread` | Show current session/thread ID and recent runs |
| `/prompt list` | List prompt templates |
| `/prompt show <cat/name>` | Show prompt template |
| `/prompt reload` | Clear prompt cache and reload local `.md` templates |

### Skill

| Command | Description |
|---------|-------------|
| `/skill` | Show `/skill` usage and current override |
| `/skill list [query]` | List active skills or filter by query |
| `/skill info [name]` | Show overview table (all skills) or detailed health & evolution card (single skill) |
| `/skill <name>` | Force-activate skill override |
| `/skill off` | Clear skill override |
| `/skill evolve [<name> \| new [name] <pattern>]` | Run evolution cycle, evolve a specific skill, or capture a new skill pattern |

> Note: Discovering non-core builtin skills uses the agent's `skill_search` tool; `/skill list [query]` filters currently registered active skills.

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
- `SQLiteSkillStore` — storage + version DAG + 4 counter metrics
- `SkillSelector` — quality filter + LLM hybrid selection
- `SkillInjectionMiddleware` — `before_model` injection
- `SkillMetricsMiddleware` — `wrap_tool_call` applied marking + `after_agent` attribution

**Layer 2 (Evolution):**
- `MetricMonitor` — triggers when effective_rate < threshold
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

When enabled, skills with persistently low `effective_rate` auto-trigger:
1. `IVEFocuser` diagnoses weaknesses (5 questions)
2. `LLMMutator` rewrites skill text
3. `ScoreDeltaGate` ensures mutation scores higher than original
4. `GitRatchet` auto-rollbacks on degradation

Manual trigger: `/skill evolve` (cycle), `/skill evolve <name>`, or `/skill evolve new [name] <pattern>`.

### Evaluation & Visual Cards

When enabled, runs asynchronously after each task:
- `SkillJudgmentAnalyzer` — LLM judges if each skill was applied + records deviation
- `TaskQualityJudge` — 4-dimension weighted scoring
- `ResponseContractChecker` — scans skill text keywords to compile applicable rules, checks response compliance
- `RuntimeTracker` — tracks applied-rate trend, provides degradation signal

View Rich visual overview tables and detailed health cards (with bilingual core skill descriptions and localized health advice): `/skill info` or `/skill info <name>`.

### Builtin Skills

Engram ships with 36 builtin skills across 5 categories:

| Category | Count | Examples |
|----------|-------|----------|
| core | 12 | deep-research, source-verification, plan, spike, skill-creator, test-driven-development, systematic-debugging |
| research | 11 | arxiv, osint-investigation, systematic-literature-review, research-paper-writing, consulting-analysis |
| software-development | 7 | github-code-review, github-pr-workflow, github-repo-management, node-inspect-debugger, python-debugpy |
| creative | 3 | architecture-diagram, chart-visualization, frontend-design |
| productivity | 2 | code-documentation, ppt-generation |

> Core skills auto-load on startup. Other categories are discoverable on demand via the agent's `skill_search` tool (and active skills can be listed/filtered with `/skill list [query]`).

---

## Long-Term Memory

Engram implements a 5-layer long-term memory system. Memory traces are stored as Markdown (`traces.md`) — the truth source — with BM25 retrieval and Ebbinghaus decay.

### Enable

```env
ENGRAM_MEMORY_USE=default
```

### Configuration

| Variable | Description | Default |
|----------|-------------|---------|
| `ENGRAM_MEMORY_USE` | Memory provider (empty = disabled, `default` = enabled) | empty |
| `ENGRAM_MEMORY_STORAGE_PATH` | Markdown truth source directory | `.engram/memory` |
| `ENGRAM_MEMORY_ENABLE_RECALL` | before_model recall injection | `true` |
| `ENGRAM_MEMORY_ENABLE_EXTRACT` | after_model real-time extraction | `false` |
| `ENGRAM_MEMORY_TOKEN_BUDGET` | Recall injection token budget | `2000` |
| `ENGRAM_MEMORY_PHASE2_ENABLED` | L5 auto-consolidation worker | `false` |
| `ENGRAM_MEMORY_PHASE2_TURNS` | Consolidation trigger every N turns | `3` |

### How It Works

1. **Recall (L4)** — Every `before_model`, `MemoryMiddleware` retrieves relevant memories via BM25, injects them as a per-call `HumanMessage` (protects prompt caching), and writes `recalled_memories` index to state.
2. **Active Persistence (`save_memory` + `/memory` + `Ctrl+G`)** — Beyond background extraction, the agent can explicitly call the builtin `save_memory(content, memory_type, importance)` tool when you ask it to remember preferences/facts/workflows; users can run `/memory save [n]` or `/memory consolidate` at any time, or manage traces interactively in the TUI `Ctrl+G` Memory panel (`a` add trace, `s` consolidate now, `d` delete selected, `c` clear user partition). All operations run via Gateway endpoints (`POST /memory/traces`, `POST /memory/save-turns`, `POST /memory/consolidate`, `GET /memory/stats`, `GET`/`DELETE /memory/traces`).
3. **Consolidation (L5)** — Every N turns (default `3`), `MemoryConsolidationMiddleware` non-blocking submits a task to the consolidation queue:
   - **With Redis (`ENGRAM_REDIS_URL` configured)**: tasks are published to a Redis Stream consumer group (`consolidators`, consumed by `consolidation_worker`) with `XPENDING`/`XCLAIM` crash recovery (`reclaim_pending`) and dead-letter auditing (`{stream_key}:dlq`) after retry exhaustion.
   - **Without Redis (in-process `MemoryWorker`)**: tasks run in an in-memory daemon thread queue. Graceful process exit drains queued tasks via `shutdown(timeout=...)`, **but an abnormal process crash loses unconsumed in-memory consolidation tasks**. Configure `ENGRAM_REDIS_URL` when crash-resilient consolidation is required.
4. **Persistence** — All traces stored in `.engram/memory/traces.md` (YAML frontmatter + content, `<!-- trace: {id} -->` separators).
5. **Decay & Deletion** — Ebbinghaus formula computed lazily at retrieve time (no background tasks). Forgotten traces are marked `metadata.forgotten=True` and filtered by retriever; explicit hard deletion via `DELETE /memory/traces` (`trace_id`, `user_id`+`thread_id`, or `user_id`, with `preview=true` dry-run) removes matching records consistently across hot (Redis), cold (Postgres), and Markdown layers.

### Observability

- `.engram/memory/traces.md` — all memory traces (truth source)
- Journal events: `memory.encode`, `memory.consolidate`, `memory.reconsolidate`, `memory.associate`
- Worker actor in operation_log: `worker:{thread_id}:{turn_count}`

---

## Multi-Agent

Engram supports zero-config internal self-copies (**Subagent**) out of the box in **Expert** mode (`Default` lightweight mode stays lean without multi-agent overhead), and can also delegate coding sub-tasks to opt-in external coding agents (**Specialists**: `pi`, `codex`, `claude`).

### Default & Opt-In Configuration

By default (`ENGRAM_MULTIAGENT_ENABLED=true`), Engram mounts only the builtin `subagent` (`ENGRAM_MULTIAGENT_SPECIALISTS=subagent`), requires zero external CLI/API setup, and exposes `delegate_to_subagent` in **Expert** mode:

- **Isolated context**: pass `context_summary` and `success_criteria` so subagents stay focused without inheriting noisy parent history
- **Shared sandbox**: inherits parent `sandbox_id` via `state["sandbox"]`
- **Parallel fan-out**: multiple `delegate_to_subagent` calls run concurrently up to `ENGRAM_MULTIAGENT_MAX_CONCURRENT` (default `3`)
- **Streaming & observability**: emits `subagent_start` / `subagent_progress` / `subagent_end` SSE events plus `15s` keepalive heartbeats; live progress appears in `#exec-panel`, compact notices and full `/expand` results appear in `ConversationLog`, `Esc` cancels active subagents, and `Ctrl+U` (Inspector) / `Ctrl+B` (Settings) expose status and local `.env` controls

External specialists (`pi`, `codex`, `claude`) remain opt-in by explicitly setting `ENGRAM_MULTIAGENT_SPECIALISTS` (auto-install is disabled by default: `ENGRAM_MULTIAGENT_PI_AUTO_INSTALL=false`):

```env
ENGRAM_MULTIAGENT_ENABLED=true
ENGRAM_MULTIAGENT_SPECIALISTS=subagent,pi,codex,claude
```

### Configuration

| Variable | Description | Default |
|----------|-------------|---------|
| `ENGRAM_MULTIAGENT_ENABLED` | Multi-agent master switch | `true` |
| `ENGRAM_MULTIAGENT_SPECIALISTS` | Enabled specialists (comma-separated) | `subagent` |
| `ENGRAM_MULTIAGENT_MAX_CONCURRENT` | Max concurrent subagents | `3` |
| `ENGRAM_MULTIAGENT_SUBAGENT_TOOL_GROUPS` | Tool permission groups for subagents | `core` |
| `ENGRAM_MULTIAGENT_PI_AUTO_INSTALL` | Auto-install `pi` CLI if missing | `false` |
| `ENGRAM_MULTIAGENT_AUTO_APPROVE` | Auto-approve specialist calls | `true` |
| `ENGRAM_MULTIAGENT_L2_ENABLED` | L2 evolution layer | `false` |
| `ENGRAM_MULTIAGENT_L3_ENABLED` | L3 eval layer | `false` |

### Pi Specialist (own API key, no login)

Pi supports multiple providers — your existing DeepSeek key works directly:

```env
ENGRAM_MULTIAGENT_PI_PROVIDER=deepseek
ENGRAM_MULTIAGENT_PI_API_KEY=sk-your-deepseek-key
```

Install pi CLI: `npm install -g @earendil-works/pi-coding-agent --ignore-scripts`

Engram auto-detects `DEEPSEEK_API_KEY` if provider/api_key not explicitly set.

### Codex / Claude Specialists

Require their respective CLI + platform credentials:
- Codex: `npm install -g @openai/codex` → `codex login` → `~/.codex/auth.json`
- Claude: `npm install -g @anthropic-ai/claude-code` → `claude` login → `~/.claude/.credentials.json`

> These CLIs are platform-bound (OpenAI / Anthropic). For own API key coding, use Pi specialist.

### Shared Sandbox

Specialists and subagents share the lead agent's Docker sandbox:
- **Subagent**: `SandboxMiddleware.abefore_model` restores ContextVar from `state["sandbox"]` — reuses parent `sandbox_id`
- **Specialist**: MCP command includes `--sandbox-url` — specialist connects to lead's Docker container via HTTP

---

## Sandbox

### Local Sandbox

Host process execution guarded by `LocalSecurityGuard` (fail-closed command allowlist and workspace path containment; arbitrary interpreters, shell variable expansion, and directory escapes are blocked). For development or constrained read/write checks:

```env
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.local.local_sandbox_provider:LocalSandboxProvider
```

> Full arbitrary shell execution requires `DockerSandboxProvider` container isolation. Disable host bash explicitly with `ENGRAM_SANDBOX_ALLOW_HOST_BASH=false` if needed.

### Docker Sandbox

Container isolation. For production:

```env
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.docker.docker_sandbox_provider:DockerSandboxProvider
ENGRAM_SANDBOX_IMAGE=all-in-one-sandbox:latest
```

Pull image first:
```bash
docker pull all-in-one-sandbox:latest
```

### Windows + WSL2

```env
ENGRAM_SANDBOX_EXECUTOR=wsl
ENGRAM_SANDBOX_WSL_DISTRO=Ubuntu
```

### Features

- **Warm pool** — `ENGRAM_SANDBOX_REPLICAS=3` pre-creates containers at startup
- **Idle destroy** — `ENGRAM_SANDBOX_IDLE_TIMEOUT=600` auto-destroys after 10min idle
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

### Reload & Credential Sanitization

```
/mcp reload
```

`/mcp` and `/mcp reload` manage servers through the gateway (`/mcp/servers`, `/mcp/reload`). `CredentialSanitizer` automatically redacts sensitive headers, environment variables, and CLI arguments before persisting `.engram/mcp_servers.yaml`, writing logs, or returning errors to the LLM.

---

## Model & Provider Switching

### Routing Chain

`FallbackChatModel` constructs role-based chains. On transient failures, auto-degrades to the next provider. DeepSeek always sits at the chain tail.

```
researcher: [openai, qwen] → deepseek (fallback tail)
reporter:   [openai, qwen] → deepseek (fallback tail)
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

| Provider | Default Model | Window |
|----------|---------------|--------|
| deepseek | deepseek-v4-flash | 200K |
| openai | gpt-4.1-mini | — |
| qwen | qwen-plus | — |

---

## Docker Deployment

Engram ships with a Dockerfile + docker-compose for one-command deployment.

### Quick Start

```bash
# 1. Copy config
cp .env.example .env
# Edit .env — fill in DEEPSEEK_API_KEY=sk-xxx and ENGRAM_GATEWAY_AUTH_TOKEN=replace-with-strong-token

# 2. Start Gateway + Postgres + Redis + Consolidation Worker
docker compose up -d

# 3. Connect from host TUI/CLI (fail-closed Bearer auth uses ENGRAM_GATEWAY_AUTH_TOKEN)
engram --gateway-url http://127.0.0.1:8000

# 4. Or run an interactive agent container directly
docker compose run --rm agent
docker compose run --rm agent run "Analyze AI agent trends 2026"
```

> **Token consistency note:** `gateway` binds `0.0.0.0:8000` inside the container under fail-closed auth; if `ENGRAM_GATEWAY_AUTH_TOKEN` is empty, every endpoint except `GET /health` returns `401`. In PowerShell, `$env:ENGRAM_GATEWAY_AUTH_TOKEN` only applies to that terminal and its child processes. To connect from another terminal on the host, put the exact same `ENGRAM_GATEWAY_AUTH_TOKEN=...` in the project-root `.env`. After changing the token, run `docker compose up -d --force-recreate gateway`.

### What's Inside the Image

- Python 3.12 + all dependencies (pyyaml, langchain, etc.)
- Node.js 20 (for MCP stdio servers + pi coding agent)
- Default env: `ENGRAM_MEMORY_USE=default`, `ENGRAM_MULTIAGENT_ENABLED=true`
- Container sandbox disabled by default (`ENGRAM_SANDBOX_USE=${ENGRAM_GATEWAY_SANDBOX_USE:-}`) so host `.env` sandbox paths do not conflict inside slim containers; set `ENGRAM_GATEWAY_SANDBOX_USE` when you intentionally want sandbox enabled in the container

### Sandbox in Docker

**Default (Host `.env` isolation)** — `docker-compose.yml` maps `ENGRAM_SANDBOX_USE=${ENGRAM_GATEWAY_SANDBOX_USE:-}` so a host `.env` `DockerSandboxProvider` or host path setting will not break container startup. To enable a local sandbox inside the container, set `ENGRAM_GATEWAY_SANDBOX_USE=engram.backend.agents.sandbox.local.local_sandbox_provider:LocalSandboxProvider`.

**Docker sandbox (isolated)** — agent runs commands in a separate sandbox container. Requires Docker socket mount and setting `ENGRAM_GATEWAY_SANDBOX_USE`:

```yaml
# docker-compose.yml — uncomment:
volumes:
  - /var/run/docker.sock:/var/run/docker.sock
```

```env
# .env (or shell env):
ENGRAM_GATEWAY_SANDBOX_USE=engram.backend.agents.sandbox.docker.docker_sandbox_provider:DockerSandboxProvider
ENGRAM_SANDBOX_EXECUTOR=local
```

### Data Persistence

| Host path | Container path | Content |
|-----------|---------------|---------|
| `./.engram/` | `/app/.engram/` | DB, logs, artifacts, memory traces, MCP config |
| `./skills/` | `/app/skills/` | User-uploaded skills |
| `./.env` | `/app/.env` | Environment config (Ctrl+B panel can write back) |

### Common Commands

```bash
# Start gateway + postgres + redis + consolidation worker
docker compose up -d

# TUI mode (containerized agent service)
docker compose run --rm agent

# CLI scrolling mode
docker compose run --rm agent cli

# Single research
docker compose run --rm agent run "your question"

# Expert mode (single research)
docker compose run --rm agent run "your question" --expert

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

# Multi-Agent (specialist + L2/L3)
ENGRAM_MULTIAGENT_ENABLED=true
ENGRAM_MULTIAGENT_L2_ENABLED=true
ENGRAM_MULTIAGENT_L3_ENABLED=true

# Pi specialist (own DeepSeek key, no login)
ENGRAM_MULTIAGENT_PI_PROVIDER=deepseek
ENGRAM_MULTIAGENT_PI_API_KEY=sk-xxx

# Docker sandbox
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.docker.docker_sandbox_provider:DockerSandboxProvider
ENGRAM_SANDBOX_EXECUTOR=wsl              # Windows + WSL2

# MCP tools
ENGRAM_MCP_ENABLED=true
```

### Scenario 3: Development (local sandbox, no Docker)

```env
DEEPSEEK_API_KEY=sk-xxx
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.local.local_sandbox_provider:LocalSandboxProvider
ENGRAM_SKILL_ENABLED=true
ENGRAM_MEMORY_USE=default
ENGRAM_MULTIAGENT_ENABLED=true
```

### Scenario 4: Coding Agent (pi specialist focus)

```env
DEEPSEEK_API_KEY=sk-xxx

# Pi specialist with DeepSeek
ENGRAM_MULTIAGENT_ENABLED=true
ENGRAM_MULTIAGENT_SPECIALISTS=pi,subagent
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
- `.engram/memory/traces.md` — all memory traces (truth source, human-readable Markdown)
- Journal events in `.engram/logs/threads/<thread_id>/runs/<run_id>/events.jsonl` — `memory.encode`, `memory.consolidate`, `memory.reconsolidate`
- Worker actor in operation_log: `worker:{thread_id}:{turn_count}`

**Tune consolidation frequency:**
```env
# More frequent (every 5 turns — faster memory building, more LLM cost)
ENGRAM_MEMORY_PHASE2_TURNS=5

# Less frequent (every 20 turns — slower, cheaper)
ENGRAM_MEMORY_PHASE2_TURNS=20
```

**Memory doesn't appear?**
1. Check `ENGRAM_MEMORY_USE=default` in `.env`
2. Check `.engram/memory/traces.md` exists (auto-created on first encode)
3. First N turns: no consolidation yet (worker triggers at turn N)
4. Recall needs existing traces — empty store = no recall

### Multi-Agent

**Subagent delegation (Expert mode):**
- Activated automatically in **Expert** mode when `ENGRAM_MULTIAGENT_ENABLED=true` (`Default` lightweight mode keeps prompt/tools lean without `delegate_to_subagent`)
- Agent calls `delegate_to_subagent(goal=..., context_summary=..., success_criteria=...)` and fans out parallel subagents up to `ENGRAM_MULTIAGENT_MAX_CONCURRENT` (`3` by default)
- Live subagent activity streams to `#exec-panel` (with `15s` keepalive heartbeats), compact start/end cards render in `ConversationLog` (run `/expand` for full output), `Esc` propagates cancellation, and `Ctrl+U` / `Ctrl+B` inspect and configure multi-agent settings

**Opt-in external specialists (`pi` / `codex` / `claude`):**
1. Explicitly add them to `ENGRAM_MULTIAGENT_SPECIALISTS` (e.g., `ENGRAM_MULTIAGENT_SPECIALISTS=pi,subagent`)
2. Ensure the CLI is installed (e.g., `pi --version`, or `npm install -g @earendil-works/pi-coding-agent`; `ENGRAM_MULTIAGENT_PI_AUTO_INSTALL=false` by default)
3. API key available: `DEEPSEEK_API_KEY` in `.env` (auto-detected) or `ENGRAM_MULTIAGENT_PI_API_KEY`
4. Agent calls `delegate_to_specialist(goal=..., success_criteria=...)`; `ENGRAM_MULTIAGENT_AUTO_APPROVE=true` requires no human confirmation

**Subagent vs Specialist:**
- **Subagent** = Engram self-copy (same LLM, isolated `context_summary` + `success_criteria`, shared sandbox, `core` tool group by default) — enabled by default in Expert mode
- **Specialist** = External CLI agent (`pi`/`codex`/`claude`, own LLM, shared sandbox) — opt-in via `ENGRAM_MULTIAGENT_SPECIALISTS` for specialized coding tasks

### Skill System

**Only core skills loaded?**
- By design: only `builtin_skills/core/` auto-loads at startup (12 skills)
- Other categories (research/creative/software-development/productivity) are discoverable on demand via the agent's `skill_search` tool (and `/skill list [query]` lists/filters registered active skills)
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
- Agent must write to `/mnt/engram/user-data/` (mount area) — DockerPathGuard enforces this
- Files outside mount area (e.g. `/tmp`) are lost when container is destroyed (`--rm`)
- Check `.engram/sandbox/aio_docker/<sandbox_id>/` on Windows host for persisted files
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
- **Left log**: User messages (safety-orange left-bar cards) + assistant answers (Markdown) + tool call lines + Thought fold rows + compact `/report` summary cards.
- **Live execution panel (`#exec-panel`)**: Displays live `Round X/Y · thinking…` progress, active tool name, elapsed timer, and `Esc cancel` hint while a run is active.
- **Bottom input box**: Concrete surface + heavy safety-orange left bar, per-command inline completion & non-insertable Usage hints, and `Build · model` info line.
- **Status bar**: Left: running spinner / `Round X/Y · running`. Right: token usage & `[/help]`.
- **Right SidePanel** (wide screens ≥160 cols): Hardware spec sheet showing `01 // GATEWAY`, `02 // CONTEXT`, `03 // SANDBOX`, and `04 // MCP`.

### Bilingual Hot-Switch & Unified Settings

- Run `/lang` (or `/lang zh` / `/lang en`) at any time to hot-switch the welcome view, `SpecHeader`, `StatusBar`, `SidePanel`, and command descriptions without restarting, while persisting `ENGRAM_LOCALE` to `.env`.
- Press `Ctrl+B` to open the unified `.env` Settings panel (aligned with `/guide` fields for LLM providers, Tavily, Skill, MCP, Sandbox, and Long-Term Memory + Redis/Postgres tiers).

### Thought Folding

Reasoning tokens fold into a summary line: `+ Thought: 120ms`

- `/expand` — unfold last round's full Thought + tool results
- `/thinking off` — hide Thought fold rows

### Copy

Both direct drag and `Shift+drag` select text across the welcome view & conversation log (highlighted in safety orange) and automatically copy to the system clipboard (native OS clipboard + OSC 52, alongside terminal-native selection). Press `Esc` to clear the active selection.

### Research Cockpit Shortcuts

| Key | Action |
|---|---|
| `Ctrl+K` | Session switcher — gateway session list + new session (fresh thread) |
| `Ctrl+O` | Run timeline — run history + persisted event log |
| `Ctrl+G` | Memory panel — stats + traces (`a` add / `s` consolidate / `d` delete / `c` clear) |
| `Ctrl+U` | Inspector — model/mode/capabilities + context budget |
| `Ctrl+N` | MCP panel |
| `Ctrl+B` | Settings panel (local `.env`, aligned with `/guide`) |
| `Ctrl+L` | Clear screen |
| `Esc` | Close any overlay (works even while an input has focus) / interrupt a run |
| `Ctrl+C` | Quit |

All TUI conversation streams, steer injections (`/sessions/{id}/steer`), cancellations (`Esc` → `/sessions/{id}/cancel`), MCP operations, and cockpit panels run through the unified Gateway (`--gateway-url` / `ENGRAM_GATEWAY_URL`, default `http://127.0.0.1:8000` managed by `GatewaySupervisor` in local mode, or Bearer-authenticated via `ENGRAM_GATEWAY_AUTH_TOKEN` in remote mode). `/help` prints the same shortcut table — keep them in sync when bindings change.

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
2. Server `enabled: true` in `mcp_servers.yaml`
3. `command` is executable (e.g. `npx` requires Node.js)
4. `/mcp list` to check status, `/mcp reload` to retry

### Docker sandbox fails to start

1. Docker daemon running: `docker info`
2. Image pulled: `docker pull all-in-one-sandbox:latest`
3. Windows + WSL2: `ENGRAM_SANDBOX_EXECUTOR=wsl`
4. Port not occupied: adjust `ENGRAM_SANDBOX_PORT`

### Context overflow in long conversations

Engram has context governance (DefaultStrategy) for auto-externalization and compaction. If issues persist:
1. `Ctrl+L` to clear the screen
2. Check `current_tokens` in status bar
3. Expert mode has more aggressive governance

---

## FAQ

**Q: Do I have to use DeepSeek?**

A: No. DeepSeek is the default and serves as the fallback chain tail. You can use only OpenAI or Qwen. However, configuring DeepSeek as a fallback is recommended — it's affordable and stable.

**Q: What's the difference between Skills and MCP tools?**

A: Skills are "research process knowledge" (know how) — prompt-level injections, not executable. MCP tools are "external capabilities" (do something) — function calls, executable. "How to verify a source" is a skill. "Execute a web search" is a tool.

**Q: Will skill evolution modify my skill files?**

A: Yes. When Layer 2 is enabled, `LLMMutator` varies skill text and creates new versions (version DAG). `GitRatchet` ensures auto-rollback on degradation. All changes are recorded in SQLite — run `/skill info <name>` to view recent evolutions and health metrics.

**Q: How to disable all advanced features for simple chat?**

A:
```env
ENGRAM_SKILL_ENABLED=false
ENGRAM_MCP_ENABLED=false
ENGRAM_SANDBOX_USE=
```
Then `/default` for lightweight mode.

**Q: How to write my own skill?**

A: Create a subdirectory under `skills/` with a `SKILL.md` (frontmatter + body). Restart Engram or run `/skill list`. See [Skill System](#skill-system).

**Q: How to run tests?**

A:
```bash
# All tests
python -m pytest engram/backend/tests/ -q

# Skill module only
python -m pytest engram/backend/tests/v1/unit/skill/ -q

# Eval layer only
python -m pytest engram/backend/tests/v1/unit/skill/eval/ -q
```

---

<div align="center">

<sub>Questions? Open an issue.</sub>

</div>
