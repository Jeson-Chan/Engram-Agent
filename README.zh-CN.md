<div align="center">

<p><img src="docs/assets/engram-logo.svg" alt="ENGRAM" width="720" /></p>

# Engram

跑在终端里的研究助手。你可以直接向它提问、做多轮资料检索并生成 Markdown 报告。隔天重新打开服务或重启终端，它依然记得之前的对话和研究记录。

[![License: MIT](https://img.shields.io/badge/License-MIT-EA580C?style=for-the-badge&labelColor=17191C)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12+-F97316?style=for-the-badge&labelColor=17191C)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-web%20service-3A3F47?style=for-the-badge&labelColor=17191C)](https://fastapi.tiangolo.com/)
[![LangGraph](https://img.shields.io/badge/LangGraph-agent%201.x-3A3F47?style=for-the-badge&labelColor=17191C)](https://github.com/langchain-ai/langgraph)
[![Redis](https://img.shields.io/badge/Redis-hot%20cache-EA580C?style=for-the-badge&labelColor=17191C)](https://redis.io/)
[![Postgres](https://img.shields.io/badge/Postgres-memory-3A3F47?style=for-the-badge&labelColor=17191C)](https://www.postgresql.org/)
[![Docker](https://img.shields.io/badge/Docker-compose-22C55E?style=for-the-badge&labelColor=17191C)](https://www.docker.com/)

简体中文 · [English](README.md)

</div>

---

## 能做什么

- **研究复杂问题，生成可读报告**：面对需要多方查证的问题，它会自动拆解思路、多轮检索核对，最终整理成结构清晰、带重点摘要的研究报告，不用自己反复开网页拼凑。
- **真正记得住的长期记忆**：对话里提到的个人偏好、项目背景和重要结论，既能自动沉淀，也能随时让它记住或手动增删，隔天重新打开也能记住。
- **专注的全屏工作区**：每次打开都能直接开新对话或一键续接历史记录。查资料时实时看到进度，支持中途插话纠偏、随时中断，也支持中英文即时切换。
- **按需启用专业能力**：日常问答保持轻快流畅，遇到深度研究或专业任务时才调用对应技能与外部工具，减少多余步骤和干扰。
- **统一 PostgreSQL 持久化**：会话、检查点、运行记录、长期记忆、Skill 与多 Agent 指标统一持久化到单个 PostgreSQL 数据库（`ENGRAM_PG_DSN`）。本地只需 `docker compose up -d postgres`（或连接已有本机实例），也可一键切换至带 Redis 热缓存的完整容器版。

## 3 分钟快速上手

准备条件需要：**Python 3.12+**、**PostgreSQL**（可用 `docker compose up -d postgres` 或本机实例）和一个 **DeepSeek API Key**（其他 OpenAI 兼容接口也可以）。

### 1. 安装

```bash
git clone https://github.com/Jeson-Chan/Engram-Agent.git
cd Engram-Agent
pip install -e .
```

> 普通使用只需运行 `pip install -e .`。
> - 如需运行测试与质量门禁，可安装 `pip install -e ".[dev]"`。
> - 如需扩展模型提供商，可安装 `pip install -e ".[anthropic,gemini,ollama]"`（或 `pip install -e ".[providers]"`）。
> - 如需 Docker 容器沙箱支持，可安装 `pip install -e ".[docker]"`。

### 2. 初始化配置

```bash
engram init
```

按提示填入 API Key（和可选的搜索 Key），它会在当前目录生成 `.env` 并写入默认的 `ENGRAM_PG_DSN`（`postgresql://engram:engram@localhost:5432/engram`）。

### 3. 启动 PostgreSQL

```bash
docker compose up -d postgres
```

> 也可使用已有的本机 PostgreSQL 实例，并相应修改 `.env` 中的 `ENGRAM_PG_DSN`。

### 4. 检查连通性

```bash
engram doctor
```

随时运行 `engram doctor` 检查本地环境、PostgreSQL 连通性、能力开关与模型配置。

### 5. 开始使用

```bash
# 打开全屏终端界面（首次启动没有 .env 时也会引导配置）
engram

# 或者直接跑一次问题
engram run "帮我对比 Python 主流异步 Web 框架"
```

本地模式下客户端会自动拉起并在退出时回收本机后台网关，只开一个终端窗口就能用。

### 常用快捷键（全屏界面）

| 快捷键 | 作用 |
| --- | --- |
| `Ctrl+E` | 展开或收起底部详情抽屉（`Report` / `Thought` / `Tools` / `Memory` 标签页） |
| `Ctrl+K` | 切换或新建会话 |
| `Ctrl+O` | 查看历史运行记录与事件 |
| `Ctrl+G` | 打开 Memory 记忆面板（`a` 添加 / `s` 巩固 / `d` 删除 / `c` 清空） |
| `Ctrl+U` | 查看当前模型、工具与运行状态 |
| `Ctrl+N` | 打开 MCP 服务面板 |
| `Ctrl+B` | 编辑本机 `.env` 配置（与 `/guide` 对齐） |
| `Ctrl+L` | 清空当前对话区显示 |
| `Esc` | 关闭当前弹窗或中断运行 |
| `Ctrl+C` | 退出 Engram |

### 常用斜杠命令

| 命令 | 作用 |
| --- | --- |
| `/help` | 查看全部可用命令与快捷键 |
| `/lang [zh\|en]` | 实时热切换界面语言（中文 / 英文） |
| `/memory save [n] \| consolidate \| recall <q> \| stats` | 沉淀近期对话、触发记忆巩固、模拟召回或查看记忆统计 |
| `/rounds [n]` | 覆写单轮最大研究/工具循环次数（`off` 恢复默认） |
| `/effort [off\|low\|medium\|high]` | 设置归一化思考强度（`off` 恢复 Provider 默认） |
| `/window [n]` | 覆写上下文压缩窗口阈值（`n >= 1000`，`off` 恢复自动识别） |
| `/report [topic] [--full]` | 生成报告摘要卡片（`--full` 直接输出全文 Markdown） |
| `/skill list \| info [name] \| <name> \| off \| evolve` | 列出、查看卡片、激活/清除或进化 Skill |
| `/expert` / `/default` | 切换深度研究（Expert）与轻量对话（Default）模式 |
| `/subagent [auto\|<1..5>\|<query>]` | **（仅 Expert 模式）** 查看/设置并行子代理策略或直接派发任务 |
| `/pi [status\|<task>]` | **（仅 Expert 模式）** 查看 Pi specialist 状态或直接派发编码任务 |
| `/model [provider] [model]` | 查看或切换 LLM Provider 与模型 |
| `/guide` | 本机 `.env` 分步配置向导 |
| `/mcp [list \| reload]` | 查看 MCP 服务状态或重载配置 |

---

## Docker 一键启动完整版

完整版拥有多端持久化以及冷热层记忆等功能，可以先通过 `engram init` 配好 `.env`，再设置一个访问令牌并启动容器：

**Linux / macOS (Bash)**：

```bash
export ENGRAM_GATEWAY_AUTH_TOKEN=replace-with-strong-token
docker compose up -d
```

**Windows (PowerShell)**：

```powershell
$env:ENGRAM_GATEWAY_AUTH_TOKEN = "replace-with-strong-token"
docker compose up -d
```

容器启动后会拉起 `8000` 端口的 Gateway、Postgres 与 Redis，以及后台记忆整理服务。接下来可以通过下面任一方式接入：

```bash
# 方式一：宿主机终端直接连容器里的网关
engram --gateway-url http://127.0.0.1:8000

# 方式二：直接用容器里的终端界面
docker compose run --rm agent
```

---

## 注意事项

- **Token 必须一致**：PowerShell 用 `$env:ENGRAM_GATEWAY_AUTH_TOKEN` 设置的令牌仅对当前窗口有效。跨终端连接容器网关时，请将相同的 `ENGRAM_GATEWAY_AUTH_TOKEN` 写入根目录 `.env`，修改后执行 `docker compose up -d --force-recreate gateway`。
- **容器默认使用 `LocalSandboxProvider`（`container` 档位）**：Docker Compose 默认在容器内启用 `LocalSandboxProvider`（`ENGRAM_SANDBOX_LOCAL_PROFILE=container`，并将宿主机工作区映射至 `/mnt/engram/project`），无需挂载 `docker.sock`。如需容器隔离，可使用 `docker compose --profile sandbox-sidecar up -d` 配合 `ENGRAM_SANDBOX_URL=http://sandbox:8080` 与 `DockerSandboxProvider`。
- **本地与 Docker 模式的数据库地址**：本地模式使用 `.env` 中的 `ENGRAM_PG_DSN`（由 `engram init` 自动写入）；Docker Compose 启动时会自动将 `ENGRAM_PG_DSN` / `ENGRAM_REDIS_URL` 覆写为容器内服务地址。
- **配置更新方式**：修改 `.env` 后通常执行 `docker compose up -d` 即可生效。只有镜像或代码变动，才需要 `docker compose up -d --build`。
- **本机设置不改远端**：界面里的 `Ctrl+B` 与 `/guide` 仅修改本机 `.env`，不会影响远端已部署的网关。

---

## 进阶用法与安全说明

<details>
<summary>连接远端网关与手动启动服务</summary>

1. **连接远端已经部署好的网关**（不需要在本地建 `.env`）：

```bash
export ENGRAM_GATEWAY_AUTH_TOKEN=your-secret-token
engram --gateway-url https://gateway.example.com:8000
```

2. **本机独立启动 FastAPI 网关**（启动后可访问 `http://127.0.0.1:8000/docs` 查看接口文档）：

```bash
python -m engram.backend.app.gateway --port 8000
```

更完整的客户端命令、Gateway HTTP API 文档、MCP 工具配置和运行参数说明见 [使用手册（中文）](docs/usage.zh-CN.md)。

</details>

<details>
<summary>安全策略与已知限制</summary>

- **非回环地址强制鉴权**：容器环境或监听非回环地址时，除 `GET /health` 外所有接口都会校验 `Authorization: Bearer <token>`，未配置或令牌不匹配一律返回 `401`。
- **本地沙箱命令白名单**：默认本地沙箱通过 `LocalSecurityGuard` 限制可执行命令与工作区路径，拦截任意解释器执行和越权访问。需要完整隔离 shell 时建议切换 `DockerSandboxProvider`。
- **MCP 凭据脱敏**：MCP 配置落盘（`.engram/mcp_servers.yaml`）、日志记录和返回给模型的错误详情都会自动隐藏敏感密钥字段。
- **内置联网搜索**：默认内置搜索依赖网络可达性，在受限离线环境下会自动回退，仅依靠本地工具与已有记忆作答。

</details>

---

## 项目目录

```text
Engram/
├── engram/              # 核心后端代码、Agent 运行时、FastAPI 网关与 TUI/CLI
├── docs/                # 使用文档、配置参考与事件契约
├── Dockerfile           # 容器镜像构建文件
├── docker-compose.yml   # Gateway + Postgres + Redis + Consolidation Worker 编排
├── pyproject.toml       # Python 依赖与代码检查配置
└── .env.example         # 环境变量示例模板
```

## 相关文档

- [使用手册（中文）](docs/usage.zh-CN.md) | [Usage Guide (English)](docs/usage.md) — 含完整 Gateway HTTP API 字段文档、架构边界与开发者质量门禁
- [环境变量与配置参考](docs/configuration.md)
- [SSE 事件流契约](docs/event-semantics.md)

## 许可证

[MIT](LICENSE)
