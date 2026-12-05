<div align="center">

<p><img src="docs/assets/engram-logo.gif" alt="ENGRAM" width="640" /></p>

# Engram

一个记得住你的研究助手。它直接跑在你的终端里（TUI/CLI）：提一个问题，深度研究答案，可生成报告；隔天再回来，它还记得你们在聊什么，服务重启过、快缓存清空过，都没关系。所有客户端均通过统一的 Gateway-First FastAPI 执行面运行，内置 Bearer 鉴权与本地无感生命周期托管。

[![License: MIT](https://img.shields.io/badge/License-MIT-7c6ff0?style=for-the-badge)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12+-45c4b8?style=for-the-badge)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-web%20service-009488?style=for-the-badge)](https://fastapi.tiangolo.com/)
[![LangGraph](https://img.shields.io/badge/LangGraph-agent%201.x-5aa9e5?style=for-the-badge)](https://github.com/langchain-ai/langgraph)
[![Redis](https://img.shields.io/badge/Redis-hot%20cache-DC382D?style=for-the-badge)](https://redis.io/)
[![Postgres](https://img.shields.io/badge/Postgres-memory-4169E1?style=for-the-badge)](https://www.postgresql.org/)
[![Docker](https://img.shields.io/badge/Docker-compose-2496ED?style=for-the-badge)](https://www.docker.com/)

简体中文 · [English](README.md) · [日本語](README.ja.md)

</div>

---

## 功能特性

- **实时对话** —— 推理和搜索的过程、答案文本，边发生边显示，不用对着加载图标干等
- **研究模式** —— 一个问题变成一份流式报告，随时回来翻看
- **长期记忆** —— 会话经得起重启；快缓存清空了也不丢东西
- **就在终端里** —— 自带全屏 TUI（`engram`）、滚动 CLI（`engram cli`）与脚本模式（`engram run`）
- **Gateway-First 统一执行面** —— FastAPI 网关统一承载执行、SSE 断线续传（`Last-Event-ID`）、会话、记忆、MCP 与 Skill（Swagger 见 `/docs`）

## Demo

## 安装

需要 Python 3.12+ 和一个 DeepSeek API key（任何 OpenAI 兼容服务也行）。

```bash
git clone https://github.com/Jeson-Chan/Engram-Agent.git
cd Engram-Agent
pip install -e ".[dev]"
```

## 快速开始

```powershell
engram init
engram doctor
engram
```

首次本地启动会引导填写 API key（或先运行 `engram init`）。`engram`（TUI）、`engram cli` 与 `engram run` 全部经由 FastAPI 网关执行：本地模式下 `GatewaySupervisor` 会自动拉起并托管本机回环网关（`127.0.0.1:8000`），用户完全无感，并自动生成 256-bit Bearer Token。`engram doctor` 可做可选体检（能力矩阵 + 连通性）。

连接远端网关（非回环地址，无需本地 `.env`）：

```bash
export ENGRAM_GATEWAY_AUTH_TOKEN=your-secret-token
engram --gateway-url https://gateway.example.com:8000
```

驾驶舱里：

| 快捷键 | 作用 |
|---|---|
| `Ctrl+K` | 会话切换 / 新建会话 |
| `Ctrl+O` | Run 时间线（运行历史 + 持久事件） |
| `Ctrl+G` | Memory 面板（热/冷/遗忘计数） |
| `Ctrl+U` | Inspector（模型/模式/能力 + 运行环境） |
| `Esc` | 关闭任何弹层 |

## 网关（统一执行面）

TUI、CLI 与单次研究均经由 FastAPI 网关（`engram/backend/app/gateway/`）执行，提供执行与控制端点（`/sessions/{id}/chat`、`/research`、`/cancel`、`/steer`、`/report`、`/messages`、支持 `Last-Event-ID` 断线续传的 SSE `/runs/{run_id}/stream`）、会话与状态（`/status`、`/capabilities`）、`/mcp/servers`、`/skills` 与 `/memory`（支持 `DELETE /memory/traces` 热冷层一致硬删除）。

**安全边界：** 非回环监听地址与容器环境遵循 **Fail-closed** 策略——除 `GET /health` 外所有端点均强制校验 `Authorization: Bearer <token>`（未设或 mismatch 一律返回 `401`）。

### 本地后端（自动托管或手动启动）

日常直接运行 `engram` / `engram cli` / `engram run` 即可，由 `GatewaySupervisor` 自动托管回环网关。如需独立手动启动网关（Swagger 见 `/docs`）：

```bash
python -m engram.backend.app.gateway --port 8000
```

默认 Markdown 单层记忆；要分层可配 Redis/PG（TUI 里 `/guide` 有引导步骤）。`.env` 配置改动则需重启网关进程。

### Docker 启动后端

容器默认监听 `0.0.0.0:8000`（Fail-closed 鉴权），启动前需设置 `ENGRAM_GATEWAY_AUTH_TOKEN`：

```bash
export ENGRAM_GATEWAY_AUTH_TOKEN=replace-with-strong-token
docker compose up -d
```

宿主机 TUI/CLI 连接容器网关：

```bash
engram --gateway-url http://127.0.0.1:8000
```

记忆分层（Redis 热层 / Postgres 冷层）由 compose 注入，`.env` 无需配 DSN。如有配置改动，需重建容器：

```bash
docker compose up -d --build
```

分层 DSN 永远 compose 优先于 `.env`。

## 安全边界与已知限制

- **Local 沙箱安全策略：** `LocalSandboxProvider` 默认启用 `LocalSecurityGuard`（Fail-closed 命令白名单与工作区路径限制，拦截任意解释器、变量展开与越权路径）。需要完整任意 shell 隔离执行时建议使用 `DockerSandboxProvider`。
- **MCP 凭据脱敏：** MCP 配置落盘（`.engram/mcp_servers.yaml`）、日志与回传 LLM 的报错均自动脱敏密钥字段。
- **内置联网搜索：** `web_search`（DuckDuckGo）需要出网访问 DuckDuckGo；受限网络下返回空结果。研究链路可依靠沙箱工具与预置记忆运行。

## 许可证

[MIT](LICENSE)
