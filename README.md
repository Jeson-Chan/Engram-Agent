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
- **Unified PostgreSQL persistence**: Stores sessions, checkpoints, run history, long-term memory, skills, and multi-agent metrics in a single PostgreSQL database (`ENGRAM_PG_DSN`). Start PostgreSQL locally with `docker compose up -d postgres` (or point to your own instance), and upgrade to the full containerized stack with optional Redis hot caching whenever needed.

## 3-Minute Quick Start

You need **Python 3.12+**, **PostgreSQL** (via `docker compose up -d postgres` or a local instance), and a **DeepSeek API key** (any OpenAI-compatible endpoint works too).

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

### 2. Configure

```bash
engram init
```

Follow the prompts to save your API key and default `ENGRAM_PG_DSN` (`postgresql://engram:engram@localhost:5432/engram`) into `.env`.

### 3. Start PostgreSQL

```bash
docker compose up -d postgres
```

> Or use your own local PostgreSQL instance and update `ENGRAM_PG_DSN` in `.env` to match.

### 4. Check Connectivity

```bash
engram doctor
```

Run `engram doctor` at any time to check your local setup, PostgreSQL connectivity, capability switches, and LLM configuration.

### 5. Run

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

---

## Important Notes

- **Keep auth tokens identical**: In PowerShell, `$env:ENGRAM_GATEWAY_AUTH_TOKEN` only applies to the current terminal. When connecting from another terminal, put the same `ENGRAM_GATEWAY_AUTH_TOKEN` in root `.env` and run `docker compose up -d --force-recreate gateway` after changing it.
- **Container sandbox defaults to `LocalSandboxProvider` (`container` profile)**: Docker Compose runs `LocalSandboxProvider` (`ENGRAM_SANDBOX_LOCAL_PROFILE=container`, mounting the project under `/mnt/engram/project`) without needing `docker.sock`. Use `docker compose --profile sandbox-sidecar up -d` with `ENGRAM_SANDBOX_URL=http://sandbox:8080` and `DockerSandboxProvider` when you need sidecar container isolation.
- **Database DSNs in local vs. Docker mode**: Local mode reads `ENGRAM_PG_DSN` from `.env` (written automatically by `engram init`). Docker Compose automatically overrides `ENGRAM_PG_DSN` and `ENGRAM_REDIS_URL` with internal container service addresses.
- **Applying Docker updates**: After editing `.env`, `docker compose up -d` is usually enough; run `docker compose up -d --build` only when image or code contents change.
- **Local settings stay local**: `Ctrl+B` and `/guide` in the TUI only edit your local `.env` and never modify a remote gateway.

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

See the [Usage Guide](docs/usage.md) for full CLI flags, Gateway HTTP API reference, MCP tool setup, and runtime knobs.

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

- [Usage Guide (English)](docs/usage.md) | [使用手册（中文）](docs/usage.zh-CN.md) — includes the complete Gateway HTTP API reference, architecture overview, and developer quality gates
- [Configuration Reference](docs/configuration.md)
- [SSE Event Semantics](docs/event-semantics.md)

## License

[MIT](LICENSE)
