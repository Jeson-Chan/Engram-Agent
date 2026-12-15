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

- **Research complex topics, get clear reports**: Breaks down complex questions, gathers and cross-checks sources across multiple steps, and turns findings into well-structured reports with concise summaries—no manual tab juggling.
- **Long-term memory that actually sticks**: Remembers your preferences, project context, and key takeaways automatically or whenever you ask, with easy browsing and editing. Come back days later and it still remembers.
- **Focused full-screen workspace**: Opens cleanly to start a fresh chat or resume any past conversation in one step. Watch live progress as it works, steer or stop a run mid-way, and switch between English and Chinese anytime.
- **On-demand specialized capabilities**: Keeps everyday chat fast and uncluttered, while bringing in specialized workflows and external tools on demand for deeper research—without unnecessary detours.
- **Unified PostgreSQL persistence**: Stores sessions, checkpoints, run history, long-term memory, skills, and multi-agent metrics in a single PostgreSQL database (`ENGRAM_PG_DSN`), paired with Redis hot-tier caching and a background consolidation worker via `docker compose up -d`.

## Quick Start (Full Docker Stack)

You need **Docker Desktop / Docker Engine** (with Compose), **Python 3.12+**, and an **LLM API key** (DeepSeek by default; OpenAI, Qwen, Anthropic, Gemini, Zhipu, or any OpenAI-compatible endpoint works too).

### 1. Install

```bash
git clone https://github.com/Jeson-Chan/Engram-Agent.git
cd Engram-Agent
pip install -e .
```

> Use `pip install -e .` for normal usage.
> - For tests and quality gates, install `pip install -e ".[dev]"`.
> - For optional LLM providers, install `pip install -e ".[anthropic,gemini,ollama]"` (or `pip install -e ".[providers]"`).
> - For Docker container sandbox support, install `pip install -e ".[docker]"`.

### 2. Initialize Configuration

```bash
engram init
```

Follow the prompts to enter your API key (and optional Tavily search key) and press Enter to accept an automatically generated 256-bit `ENGRAM_GATEWAY_AUTH_TOKEN` (or enter a custom one). `engram init` writes `.env` with your keys, gateway token, and default `ENGRAM_PG_DSN` (`postgresql://engram:engram@localhost:5432/engram`).

### 3. Start Background Services & Verify

```bash
docker compose up -d
engram doctor
```

`docker compose up -d` starts the FastAPI gateway (`8000`), PostgreSQL, Redis, and the background memory consolidation worker. `engram doctor` verifies LLM reachability, database/cache connectivity, and `ENGRAM_GATEWAY_AUTH_TOKEN` status.

### 4. Start Using Engram

```bash
# Host TUI (automatically reads .env token and connects to the container gateway at 127.0.0.1:8000)
engram

# Or run a single research task directly
engram run "Compare popular Python async web frameworks"

# Or launch the TUI directly inside the container
docker compose run --rm agent
```

### Common Shortcuts (TUI)

| Shortcut | Action |
| --- | --- |
| `Ctrl+E` | Toggle the bottom ExpandDrawer (`Report` / `Thought` / `Tools` / `Memory` tabs) |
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
| `/memory save [n] \| consolidate \| recall <q> \| stats` | Save recent turns, trigger consolidation, dry-run recall, or inspect stats |
| `/rounds [n]` | Override max research/tool loop rounds (`off` restores default) |
| `/effort [off\|low\|medium\|high]` | Set normalized reasoning effort (`off` restores provider default) |
| `/window [n]` | Override compaction context window in tokens (`n >= 1000`, `off` restores auto) |
| `/report [topic] [--full]` | Generate a report summary card (`--full` outputs full Markdown) |
| `/skill list \| info [name] \| <name> \| off \| evolve` | List, inspect, activate/clear, or evolve skills |
| `/expert` / `/default` | Switch between deep research mode and lightweight chat mode |
| `/subagent [auto\|<1..5>\|<query>]` | **(Expert mode only)** Inspect/set parallel subagent policy or dispatch a run |
| `/pi [status\|<task>]` | **(Expert mode only)** Inspect Pi specialist diagnostics or dispatch a coding task directly |
| `/model [provider] [model]` | Show or switch LLM provider and model |
| `/guide` | Step-by-step local `.env` configuration wizard |
| `/mcp [list \| reload]` | List MCP servers or reload MCP configuration |

---

## Important Notes

- **Unified token management in `.env`**: Both host CLI/TUI and Docker containers read `ENGRAM_GATEWAY_AUTH_TOKEN` from root `.env` (auto-generated by `engram init`). If you edit the token in `.env`, recreate the gateway container with `docker compose up -d --force-recreate gateway`.
- **Container sandbox defaults to `LocalSandboxProvider` (`container` profile)**: Docker Compose runs `LocalSandboxProvider` (`ENGRAM_SANDBOX_LOCAL_PROFILE=container`, mounting the project under `/mnt/engram/project`) without needing `docker.sock`. Use `docker compose --profile sandbox-sidecar up -d` with `ENGRAM_SANDBOX_URL=http://sandbox:8080` and `DockerSandboxProvider` when you need sidecar container isolation.
- **Applying Docker updates**: After editing `.env`, `docker compose up -d` is usually enough; run `docker compose up -d --build` only when image or code contents change.
- **Local settings stay local**: `Ctrl+B` and `/guide` in the TUI only edit your local `.env` and never modify a remote gateway.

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

- [Usage Guide (English)](docs/usage.md) | [使用手册（中文）](docs/usage.zh-CN.md) — includes the complete Gateway HTTP API reference, architecture overview, and developer quality gates
- [Configuration Reference](docs/configuration.md)
- [SSE Event Semantics](docs/event-semantics.md)

## License

[MIT](LICENSE)
