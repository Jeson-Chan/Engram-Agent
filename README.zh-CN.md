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
- **统一 PostgreSQL 持久化与分层记忆**：会话、检查点、运行记录、长期记忆、Skill 与多 Agent 指标统一持久化到单个 PostgreSQL（`ENGRAM_PG_DSN`），配合 Redis 热层缓存与后台巩固 Worker，一条 `docker compose up -d` 即可拉起完整服务。

## 快速上手（Docker 完整版）

前置条件：**Docker Desktop / Docker Engine**（含 Compose）、**Python 3.12+**，以及至少一个 **LLM API Key**（默认 DeepSeek，也支持 OpenAI、通义千问、Anthropic、Gemini、智谱及自定义 OpenAI 兼容端点）。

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

按提示填入 LLM API Key（及可选的 Tavily 搜索 Key），并在 Gateway 访问令牌步骤直接回车采用自动生成的 256-bit 强随机 `ENGRAM_GATEWAY_AUTH_TOKEN`（或输入自定义令牌）。它会在项目根目录生成包含密钥、网关令牌与默认 `ENGRAM_PG_DSN`（`postgresql://engram:engram@localhost:5432/engram`）的 `.env`。

### 3. 一键启动完整版后台服务并自检

```bash
docker compose up -d
engram doctor
```

`docker compose up -d` 会一并启动 Gateway（`8000`）、PostgreSQL、Redis 与后台记忆巩固 Worker；`engram doctor` 用于校验 LLM、数据库、Redis 与 `ENGRAM_GATEWAY_AUTH_TOKEN` 状态。

### 4. 开始使用

```bash
# 宿主机直接进入全屏界面（自动读取 .env 令牌并复用 127.0.0.1:8000 容器网关）
engram

# 或直接运行单次研究任务
engram run "帮我对比 Python 主流异步 Web 框架"

# 或直接进入容器内全屏界面
docker compose run --rm agent
```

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

## 注意事项

- **`.env` 统一管理令牌**：宿主机 CLI/TUI 与 Docker 容器均直接读取根目录 `.env` 中的 `ENGRAM_GATEWAY_AUTH_TOKEN`（由 `engram init` 自动生成）。若后续修改了令牌，请执行 `docker compose up -d --force-recreate gateway` 使容器网关生效。
- **容器默认使用 `LocalSandboxProvider`（`container` 档位）**：Docker Compose 默认在容器内启用 `LocalSandboxProvider`（`ENGRAM_SANDBOX_LOCAL_PROFILE=container`，并将宿主机工作区映射至 `/mnt/engram/project`），无需挂载 `docker.sock`。如需独立容器隔离，可使用 `docker compose --profile sandbox-sidecar up -d` 配合 `ENGRAM_SANDBOX_URL=http://sandbox:8080` 与 `DockerSandboxProvider`。
- **配置更新与重建**：修改 `.env` 后通常执行 `docker compose up -d` 即可；仅在代码或镜像内容变动时才需要执行 `docker compose up -d --build`。
- **本机设置不改远端**：界面里的 `Ctrl+B` 与 `/guide` 仅修改本机 `.env`，不会影响远端已部署的网关。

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
