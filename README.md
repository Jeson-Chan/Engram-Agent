<div align="center">

<p><img src="docs/assets/engram-logo.svg" alt="ENGRAM" width="720" /></p>

# Engram

A terminal research assistant that remembers your work. Ask questions, run multi-step searches, and save Markdown reports. Come back days later or restart the process and it still keeps track of past sessions and context.

[![License: MIT](https://img.shields.io/badge/License-MIT-EA580C?style=for-the-badge&labelColor=17191C)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12+-F97316?style=for-the-badge&labelColor=17191C)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-web%20service-3A3F47?style=for-the-badge&labelColor=17191C)](https://fastapi.tiangolo.com/)
[![LangGraph](https://img.shields.io/badge/LangGraph-agent%201.x-3A3F47?style=for-the-badge&labelColor=17191C)](https://github.com/langchain-ai/langgraph)
[![Redis](https://img.shields.io/badge/Redis-hot%20cache-EA580C?style=for-the-badge&labelColor=17191C)](https://redis.io/)
[![Postgres](https://img.shields.io/badge/Postgres-memory-3A3F47?style=for-the-badge&labelColor=17191C)](https://www.postgresql.org/)
[![Docker](https://img.shields.io/badge/Docker-compose-22C55E?style=for-the-badge&labelColor=17191C)](https://www.docker.com/)

[简体中文](README.zh-CN.md) · English

</div>

---

## What It Does

- **Industrial Brutalism full-screen TUI**: Always-welcome startup with `[ ^K ] RESUME SESSION (N)` trigger, bilingual `zh`/`en` hot-switch via `/lang`, live `Round X/Y` execution progress, and per-command inline completion & usage hints.
- **Deep research reports**: Breaks down complex questions, gathers sources, and saves structured Markdown reports with compact `/report [--full]` summary cards.
- **Active + automatic tiered memory**: Agent-callable `save_memory` tool, `/memory save [n]` & `Ctrl+G` interactive panel, local Markdown storage out of the box, optional Redis + Postgres hot/cold tiers, and Phase 2 auto-consolidation (default every `3` turns).
- **Conservative Skill & MCP orchestration**: Lightweight mode avoids unwanted auto-selection; Expert mode uses per-`run_id` deduplicated LLM selection with no blind fallback, plus `/skill info` visual health cards.
- **Three terminal modes**: Full-screen TUI (`engram`), scrolling CLI (`engram cli`), and one-shot commands (`engram run "question"`).

## 3-Minute Quick Start

You need **Python 3.12+** and a **DeepSeek API key** (any OpenAI-compatible endpoint works too).

### 1. Install

```bash
git clone https://github.com/Jeson-Chan/Engram-Agent.git
cd Engram-Agent
pip install -e .
```

> Use `pip install -e .` for normal usage. Add `pip install -e ".[dev]"` only if you plan to modify the code or run tests.

### 2. Configure

```bash
engram init
```

Follow the prompts to save your API key into `.env`. You can also run `engram doctor` at any time to check local setup and connectivity.

### 3. Run

```bash
# Launch the full-screen terminal UI (also runs setup if .env is missing)
engram

# Or run a single research task directly
engram run "Compare popular Python async web frameworks"
```

In local mode, the CLI automatically starts and cleans up a local loopback gateway process for you, so you only need one terminal window.

### Common Shortcuts (TUI)

| Shortcut | Action |
| --- | --- |
| `Ctrl+K` | Switch or create a session |
| `Ctrl+O` | View run timeline and saved events |
| `Ctrl+G` | Open the Memory panel (`a` add / `s` consolidate / `d` delete / `c` clear) |
| `Ctrl+U` | Inspect model, tools, and runtime status |
| `Ctrl+N` | Open the MCP server panel |
| `Ctrl+B` | Edit local `.env` settings (aligned with `/guide`) |
| `Ctrl+L` | Clear conversation log |
| `Esc` | Close active popup or interrupt running task |
| `Ctrl+C` | Quit Engram |

### Common Slash Commands

| Command | Action |
| --- | --- |
| `/help` | List all available commands and shortcuts |
| `/lang [zh\|en]` | Hot-switch UI language between Chinese and English |
| `/memory save [n] \| consolidate \| stats` | Save recent turns, trigger consolidation, or inspect memory stats |
| `/rounds [n]` | Override max research/tool loop rounds (`off` restores default) |
| `/report [topic] [--full]` | Generate a report summary card (`--full` outputs full Markdown) |
| `/skill list \| info [name] \| <name> \| off \| evolve` | List, inspect, activate/clear, or evolve skills |
| `/expert` / `/default` | Switch between deep research mode and lightweight chat mode |
| `/model [provider] [model]` | Show or switch LLM provider and model |
| `/guide` | Step-by-step local `.env` configuration wizard |
| `/mcp [list \| reload]` | List MCP servers or reload MCP configuration |

---

## Run with Docker

To run the full stack with Postgres and Redis, create your `.env` with `engram init`, set an auth token, and start Docker Compose:

**Linux / macOS (Bash)**:

```bash
export ENGRAM_GATEWAY_AUTH_TOKEN=replace-with-strong-token
docker compose up -d
```

**Windows (PowerShell)**:

```powershell
$env:ENGRAM_GATEWAY_AUTH_TOKEN = "replace-with-strong-token"
docker compose up -d
```

Compose starts the FastAPI gateway (port `8000`), Postgres, Redis, and the background memory consolidation worker. Connect with either option:

```bash
# Connect from your host terminal
engram --gateway-url http://127.0.0.1:8000

# Or run the TUI directly inside the container
docker compose run --rm agent
```

**Note:** PowerShell's `$env:ENGRAM_GATEWAY_AUTH_TOKEN` only applies to that terminal and its child processes. When running `engram` on the host, it must receive the exact same token used by the Gateway. If you use another terminal, put `ENGRAM_GATEWAY_AUTH_TOKEN=...` in the project-root `.env` and keep the same value there. After changing the token, run `docker compose up -d --force-recreate gateway`, then connect with `engram --gateway-url http://127.0.0.1:8000`.

Containers disable host sandbox by default (`ENGRAM_SANDBOX_USE=${ENGRAM_GATEWAY_SANDBOX_USE:-}`) so host `.env` Docker/Local sandbox paths are not clobbered; set `ENGRAM_GATEWAY_SANDBOX_USE` when you intentionally want to enable a sandbox inside the container. After changing other `.env` settings, `docker compose up -d` is usually enough for Compose to update the containers; use `docker compose up -d --build` when image contents have changed. Compose injects the internal Redis and Postgres DSNs automatically, so you do not need database DSNs in `.env`.

---

## Advanced Usage & Security

<details>
<summary>Remote gateway and manual server startup</summary>

1. **Connect to a remote gateway** (no local `.env` required):

```bash
export ENGRAM_GATEWAY_AUTH_TOKEN=your-secret-token
engram --gateway-url https://gateway.example.com:8000
```

2. **Start the FastAPI gateway manually** (Swagger docs available at `http://127.0.0.1:8000/docs`):

```bash
python -m engram.backend.app.gateway --port 8000
```

See the [Usage Guide](docs/usage.md) for full CLI flags, MCP tool setup, and runtime knobs.

</details>

<details>
<summary>Security boundaries and limitations</summary>

- **Fail-closed authentication**: Non-loopback bindings and containers require `Authorization: Bearer <token>` on every endpoint except `GET /health` (returning `401` when missing or mismatched).
- **Local sandbox allowlist**: `LocalSandboxProvider` uses `LocalSecurityGuard` to restrict allowed commands and workspace paths. Use `DockerSandboxProvider` when you need full container isolation.
- **MCP credential redaction**: Sensitive keys in MCP server configs, audit logs, and tool errors are masked automatically before writing to disk or returning to the model.
- **Built-in web search**: DuckDuckGo search requires outbound internet access; on restricted networks it returns empty results and the agent falls back to local tools and memory.

</details>

---

## Repository Layout

```text
Engram/
├── engram/              # Core agent runtime, FastAPI gateway, TUI, CLI, and tests
├── docs/                # Usage guides, configuration reference, and SSE spec
├── Dockerfile           # Container image definition
├── docker-compose.yml   # Gateway + Postgres + Redis + Consolidation Worker stack
├── pyproject.toml       # Python dependencies and tool configuration
└── .env.example         # Environment variable template
```

## Documentation

- [Usage Guide (English)](docs/usage.md) | [使用手册（中文）](docs/usage.zh-CN.md)
- [Configuration Reference](docs/configuration.md)
- [SSE Event Semantics](docs/event-semantics.md)

## License

[MIT](LICENSE)
