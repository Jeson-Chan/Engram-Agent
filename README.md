<div align="center">

<p><img src="docs/assets/engram-logo.gif" alt="ENGRAM" width="640" /></p>

# Engram

A terminal research assistant that remembers your work. Ask questions, run multi-step searches, and save Markdown reports. Come back days later or restart the process and it still keeps track of past sessions and context.

[![License: MIT](https://img.shields.io/badge/License-MIT-7c6ff0?style=for-the-badge)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12+-45c4b8?style=for-the-badge)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-web%20service-009488?style=for-the-badge)](https://fastapi.tiangolo.com/)
[![LangGraph](https://img.shields.io/badge/LangGraph-agent%201.x-5aa9e5?style=for-the-badge)](https://github.com/langchain-ai/langgraph)
[![Redis](https://img.shields.io/badge/Redis-hot%20cache-DC382D?style=for-the-badge)](https://redis.io/)
[![Postgres](https://img.shields.io/badge/Postgres-memory-4169E1?style=for-the-badge)](https://www.postgresql.org/)
[![Docker](https://img.shields.io/badge/Docker-compose-2496ED?style=for-the-badge)](https://www.docker.com/)

[简体中文](README.zh-CN.md) · English

</div>

---

## What It Does

- **Live terminal output**: Reasoning steps, web searches, and answers stream into your terminal as they happen.
- **Deep research reports**: Breaks down complex questions, gathers sources, and saves structured Markdown reports.
- **Persistent memory**: Stores memory in local Markdown files out of the box with zero external databases. Add Redis and Postgres when you want multi-tier persistence.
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
| `Ctrl+G` | Open the Memory panel |
| `Ctrl+U` | Inspect model, tools, and runtime status |
| `Ctrl+B` | Edit local `.env` settings |
| `Esc` | Close active popup |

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

After changing `.env`, rebuild and restart with `docker compose up -d --build`. Compose injects the internal Redis and Postgres DSNs automatically, so you do not need database DSNs in `.env`.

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
