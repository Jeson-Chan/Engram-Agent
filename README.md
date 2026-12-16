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

- **Multi-step research**: Cross-checks sources across turns and compiles clear reports.
- **Long-term memory**: Remembers preferences, context, and takeaways across restarts.
- **Full-screen workspace**: Shows live progress and supports mid-run steering, interruption, and bilingual switching.
- **On-demand capabilities**: Keeps quick chats fast while loading specialized skills and tools when needed.
- **Persistent sessions**: Saves conversations, runs, and memories centrally so you can resume anytime.

## Quick Start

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

### 3. Start Services & Verify

```bash
docker compose up -d
engram doctor
```

### 4. Start Using Engram

```bash
# Host TUI (connect to container gateway)
engram --gateway-url http://127.0.0.1:8000

# Or run a single research task
engram run "Compare popular Python async web frameworks" --gateway-url http://127.0.0.1:8000

# Or launch the TUI inside the container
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
