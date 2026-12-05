# Engram 使用说明书

> Engram 的完整安装、配置与操作指南。
>
> **语言：** [English](usage.md) · [简体中文](usage.zh-CN.md) · [日本語](usage.ja.md)

---

## 目录

- [环境要求](#环境要求)
- [安装](#安装)
- [配置详解](#配置详解)
- [启动方式](#启动方式)
- [命令参考](#命令参考)
- [Skill 系统](#skill-系统)
- [长期记忆](#长期记忆)
- [多 Agent](#多-agent)
- [Sandbox 沙箱](#sandbox-沙箱)
- [MCP 工具配置](#mcp-工具配置)
- [模型与 Provider 切换](#模型与-provider-切换)
- [Docker 部署](#docker-部署)
- [配置场景](#配置场景)
- [使用技巧](#使用技巧)
- [TUI 操作指南](#tui-操作指南)
- [故障排查](#故障排查)
- [FAQ](#faq)

---

## 环境要求

| 项目 | 要求 |
|------|------|
| Python | 3.12+ |
| 操作系统 | Windows / Linux / macOS |
| LLM API Key | DeepSeek（默认）/ OpenAI / Qwen 至少一个 |
| Docker | 仅 Sandbox Docker 模式需要 |
| Node.js | 仅 MCP stdio server（如 freeweb-mcp）需要 |

---

## 安装

### 1. 克隆仓库

```bash
git clone https://github.com/Jeson-Chan/Engram-Agent.git
cd Engram-Agent
```

### 2. 创建虚拟环境

**Windows（PowerShell）：**
```powershell
python -m venv .venv
.venv\Scripts\activate
```

**Linux / macOS：**
```bash
python3 -m venv .venv
source .venv/bin/activate
```

> 也可使用 conda：`conda create -n engram python=3.12 && conda activate engram`

### 3. 安装依赖

```bash
# 基础安装 + 开发工具（pytest）
pip install -e ".[dev]"

# 如需 Docker 沙箱
pip install -e ".[docker]"
```

### 4. 配置环境变量

```bash
cp .env.example .env
```

编辑 `.env`，至少填入一个 API Key：

```env
DEEPSEEK_API_KEY=sk-your-key-here
```

### 5. 验证安装

```bash
engram
```

看到 Engram ASCII Logo + 欢迎页即安装成功。

---

## 配置详解

完整、始终与代码一致的变量清单（变量名、默认值、读取模块、用途）由扫描器生成：
**[configuration.md](configuration.md)**。文档或 `.env.example` 与代码漂移时 CI 失败。

```bash
engram init     # 探测本机环境，问密钥 + MCP/沙箱授权，写出显式 .env
engram doctor   # 能力三态矩阵（on / off / broken）+ 连通性检查
```

`engram init` 会问一把 LLM 密钥、一把可选 Tavily 密钥，以及两个权力授予问题
（MCP、沙箱）——未明确同意时两者保持**关闭**。只读类功能（记忆、Skill）
按探测结论启用。Docker compose 会注入全部 DSN（`ENGRAM_CHECKPOINT_DSN`、
`ENGRAM_REDIS_URL`、`ENGRAM_MEMORY_PG_DSN`），
不要把它们写进 `.env`。

### 启用沙箱（权力授予）

**Local 沙箱（宿主机进程，无隔离）：**
```env
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.local.local_sandbox_provider:LocalSandboxProvider
```

**Docker 沙箱（容器隔离）：**
```env
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.docker.docker_sandbox_provider:DockerSandboxProvider
```

> Docker 模式首次需拉取镜像：`docker pull all-in-one-sandbox:latest`
>
> Windows + WSL2：设 `ENGRAM_SANDBOX_EXECUTOR=wsl`

### 启用 MCP（权力授予）

```env
ENGRAM_MCP_ENABLED=true
```

Server 声明在 `.engram/mcp_servers.yaml`（见 [MCP 工具配置](#mcp-工具配置)）。
开关已开但文件缺失时，`engram doctor` 会把 MCP 标为 `broken` 并给出缺失路径。

---

## 启动方式

所有启动模式（`engram`、`engram cli`、`engram run`）均通过 **Gateway-First** 统一执行面（`engram/backend/app/gateway/`）运行：
- **本地模式**（回环地址，默认 `http://127.0.0.1:8000`）：`GatewaySupervisor` 自动拉起、健康探测并托管本地网关与 256-bit Bearer Token（`.engram/gateway.runtime.json`），所有客户端退出后自动回收。
- **远端模式**（通过 `--gateway-url <url>` 或 `ENGRAM_GATEWAY_URL` 指向非回环地址，如 `https://gateway.example.com:8000` 或容器内 `http://gateway:8000`）：配合 `ENGRAM_GATEWAY_AUTH_TOKEN`（`Authorization: Bearer <token>`）直连网关，跳过本地 `.env` 与首启向导。（若从宿主机连接映射在本机 `127.0.0.1:8000` 的容器网关，仍按回环地址复用该外部网关并携带 `ENGRAM_GATEWAY_AUTH_TOKEN`。）非回环与容器网关默认遵循 **Fail-closed** 鉴权策略（未配置或 Token 不匹配时，除 `GET /health` 外均返回 `401`）。

核心网关端点：
- 执行与 SSE 流：`POST /sessions/{id}/chat`、`/research`、`/cancel`、`/steer`、`/report`、`GET /sessions/{id}/messages`、`GET /runs/{run_id}/report`、`GET /runs/{run_id}/stream`（支持 `Last-Event-ID` 断线续传）
- 会话与状态：`/sessions`、`/sessions/{id}/runs`、`/runs/{run_id}/events`、`/status`、`/capabilities`、`/health`
- MCP、Skill 与记忆：`/mcp/servers`（`GET`/`POST`）、`DELETE /mcp/servers/{name}`、`POST /mcp/reload`、`/skills`、`/skills/info`、`/skills/{name}/info`、`/skills/evolve`、`/memory/stats`、`/memory/traces`（`GET`/`DELETE`）

### 1. TUI 全屏应用（默认）

```bash
engram
```

| 快捷键 | 功能 |
|--------|------|
| `Ctrl+N` | MCP 管理面板 |
| `Ctrl+L` | 清屏 |
| `Ctrl+C` | 退出 |
| `Enter` | 发送 |
| `Shift+拖动` | 选取复制 |

### 2. 传统滚动 CLI

```bash
engram cli
```

### 3. 单次研究（非交互）

```bash
engram run "分析 2026 年 AI Agent 框架发展趋势"
engram run "问题" --thread-id my-thread --run-id my-run
engram run "快速问答" --no-expert
engram run "问题" --no-artifact
engram run "问题" --gateway-url http://127.0.0.1:8000
```

---

## 命令参考

### 基础命令

| 命令 | 说明 |
|------|------|
| `/help` | 显示所有命令 |
| `/guide` | 分步配置向导（按需开启功能） |
| `/expand` | 展开上一轮 Thought + 工具结果 |
| `/thinking on\|off` | 切换 Thought 折叠显示 |

### 模式切换

| 命令 | 说明 |
|------|------|
| `/expert` | 切换到 expert 模式（深度研究） |
| `/default` | 切换到 default 模式（轻量对话） |
| `/report [topic]` | 从当前 thread 生成报告 |

### 模型与工具

| 命令 | 说明 |
|------|------|
| `/model` | 显示当前模型 |
| `/model <provider>` | 切换 provider |
| `/model <provider> <model>` | 切换 provider 并指定模型 |
| `/tools` | 列出可用工具 |
| `/thread` | 显示 thread 信息 |

### Skill 命令

| 命令 | 说明 |
|------|------|
| `/skill` `/skill list` | 列出 active skills |
| `/skill search <query>` | 搜索 builtin skills |
| `/skill <name>` | 强制使用 skill（override） |
| `/skill off` | 清除 override |
| `/skill enable/disable <name>` | 启用/禁用 skill |
| `/skill install <path> [name]` | 安装外部 skill |
| `/skill evolve <name>` | 手动触发进化 |
| `/skill capture <pattern> <name>` | 沉淀新 skill |
| `/skill history <name>` | skill 版本历史 |
| `/skill health [name]` | skill 健康报告（Layer 3） |
| `/skill eval-history <name>` | SkillJudgment 历史（Layer 3） |

### MCP 命令

| 命令 | 说明 |
|------|------|
| `/mcp` `/mcp list` | 列出 MCP server 和工具 |
| `/mcp reload` | 重新加载 MCP 配置 |

---

## Skill 系统

Skill 是**研究过程知识 bundle**——prompt-level 注入，不是可执行函数。"如何验证信源"是 skill，"执行一次搜索"是工具。

### 三层架构

**Layer 1（基础层）：**
- `SQLiteSkillStore` — 存储 + 版本 DAG + 4 计数器
- `SkillSelector` — quality filter + LLM 混合选择
- `SkillInjectionMiddleware` — `before_model` 注入
- `SkillMetricsMiddleware` — `wrap_tool_call` applied 标记 + `after_agent` 归因

**Layer 2（进化层）：**
- `MetricMonitor` — effective_rate 低于阈值时触发
- `CaptureTrigger` — 手动 capture
- `IVEFocuser` — 5 问题诊断 + 偏差证据
- `LLMMutator` — LLM 变异 skill 文本
- `ScoreDeltaGate` — 变异前后评分门控
- `GitRatchet` — 棘轮：退化时回滚

**Layer 3（评估层）：**
- `SkillJudgmentAnalyzer` — per-skill per-task LLM 判断
- `TaskQualityJudge` — 4 维评分（accuracy 0.50 / completeness 0.35 / efficiency 0.05 / depth 0.10）
- `ResponseContractChecker` — contract-aware 规则检查
- `RuntimeTracker` — applied_rate 趋势 + `degraded_skills()` 回滚信号

### 启用 Skill

```env
ENGRAM_SKILL_ENABLED=true
```

Builtin 核心 skill 自动加载。用户 skill 放在 `skills/` 目录。

### Skill 文件格式

```markdown
---
name: source-verification
description: 验证信源可靠性
allowed_tools:
  - web_search
  - browse_page
---

# Source Verification Skill

## 何时使用
需要验证信源可信度时...

## 如何做
1. 检查来源权威性
2. 交叉验证
3. ...
```

### 内置 Skills

Engram 内置 36 个 skill，分 5 类：

| 类别 | 数量 | 示例 |
|------|------|------|
| core | 12 | deep-research, source-verification, plan, spike, skill-creator, test-driven-development |
| research | 11 | arxiv, osint-investigation, systematic-literature-review, research-paper-writing |
| software-development | 7 | github-code-review, github-pr-workflow, node-inspect-debugger, python-debugpy |
| creative | 3 | architecture-diagram, chart-visualization, frontend-design |
| productivity | 2 | code-documentation, ppt-generation |

> Core 类自动加载，其余通过 `/skill search <query>` 发现。

---

## 长期记忆

Engram 实现了 5 层长期记忆系统。记忆 trace 以 Markdown（`traces.md`）存储 — truth source — 配合 BM25 检索和艾宾浩斯衰减。

### 启用

```env
ENGRAM_MEMORY_USE=default
```

### 配置

| 变量 | 说明 | 默认值 |
|------|------|--------|
| `ENGRAM_MEMORY_USE` | 记忆 provider（空=禁用，`default`=启用） | 空 |
| `ENGRAM_MEMORY_STORAGE_PATH` | Markdown truth source 目录 | `.engram/memory` |
| `ENGRAM_MEMORY_ENABLE_RECALL` | before_model 召回注入 | `true` |
| `ENGRAM_MEMORY_TOKEN_BUDGET` | 召回注入 token 预算 | `2000` |
| `ENGRAM_MEMORY_PHASE2_ENABLED` | L5 自动沉淀 worker | `false` |
| `ENGRAM_MEMORY_PHASE2_TURNS` | 每 N 轮触发沉淀 | `10` |

### 工作原理

1. **召回（L4）** — 每次 `before_model`，MemoryMiddleware 通过 BM25 检索相关记忆，注入为 per-call HumanMessage（保护 prompt caching）。
2. **沉淀（L5）** — 每 N 轮，MemoryConsolidationMiddleware 非阻塞提交任务至巩固队列：
   - **配置 Redis（`ENGRAM_REDIS_URL`）时**：任务写入 Redis Stream 消费组（`consolidators`，由 `consolidation_worker` 消费），消费者异常崩溃重启后自动认领未 ACK 任务（`reclaim_pending`），超最大重试上限后写入死信审计流并 ACK。
   - **未配置 Redis（进程内 `MemoryWorker` 内存队列）时**：正常退出时通过 `shutdown(timeout=...)` 排空队列中既有任务；**若进程发生非正常崩溃，内存队列中尚未消费的巩固任务会丢失**（明确数据丢失窗口承诺）。需要崩溃恢复保证时请配置 `ENGRAM_REDIS_URL`。
3. **持久化** — 所有 trace 存储在 `.engram/memory/traces.md`（YAML frontmatter + 正文）。
4. **衰减与一致删除** — 艾宾浩斯公式在检索时懒计算（无后台任务）；遗忘的 trace 标记 `metadata.forgotten=True` 并由 retriever 过滤。通过 `DELETE /memory/traces`（按 `trace_id`、`user_id`+`thread_id` 或 `user_id`，支持 `preview=true` 预检）可对热层（Redis）、冷层（Postgres）与 Markdown 真值源执行一致硬删除。

---

## 多 Agent

Engram 可以将子任务委派给外部 coding agent（specialist）和内部自身副本（subagent）。

### 启用

```env
ENGRAM_MULTIAGENT_ENABLED=true
ENGRAM_MULTIAGENT_SPECIALISTS=pi,codex,claude,subagent
```

### 配置

| 变量 | 说明 | 默认值 |
|------|------|--------|
| `ENGRAM_MULTIAGENT_ENABLED` | 多 Agent 总开关 | `true` |
| `ENGRAM_MULTIAGENT_SPECIALISTS` | specialist 列表（逗号分隔） | `pi,codex,claude,subagent` |
| `ENGRAM_MULTIAGENT_AUTO_APPROVE` | 自动批准 specialist 调用 | `true` |
| `ENGRAM_MULTIAGENT_L2_ENABLED` | L2 演化层 | `false` |
| `ENGRAM_MULTIAGENT_L3_ENABLED` | L3 评估层 | `false` |

### Pi Specialist（自带 API key，无需登录）

Pi 支持多 provider — 你现有的 DeepSeek key 直接可用：

```env
ENGRAM_MULTIAGENT_PI_PROVIDER=deepseek
ENGRAM_MULTIAGENT_PI_API_KEY=sk-your-deepseek-key
```

安装 pi CLI：`npm install -g @earendil-works/pi-coding-agent --ignore-scripts`

如果未显式设置 provider/api_key，Engram 会自动检测 `DEEPSEEK_API_KEY`。

### 共享 Sandbox

Specialist 与 Subagent 共享 Lead Agent 的 Docker 沙箱：
- **Subagent**：`SandboxMiddleware.abefore_model` 从 `state["sandbox"]` 恢复 ContextVar — 复用父 `sandbox_id`
- **Specialist**：MCP 命令包含 `--sandbox-url` — specialist 通过 HTTP 连接 lead 的 Docker 容器

---

## Sandbox 沙箱

### Local 沙箱

宿主机进程执行，默认由 `LocalSecurityGuard` 强制执行 Fail-closed 命令白名单与工作区路径收敛（拦截任意解释器、变量展开与越权目录访问）。需要完整任意 shell 隔离执行时建议使用 `DockerSandboxProvider`；也可显式设置 `ENGRAM_SANDBOX_ALLOW_HOST_BASH=false` 禁止宿主机 bash。

```env
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.local.local_sandbox_provider:LocalSandboxProvider
```

### Docker 沙箱

```env
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.docker.docker_sandbox_provider:DockerSandboxProvider
ENGRAM_SANDBOX_IMAGE=all-in-one-sandbox:latest
```

```bash
docker pull all-in-one-sandbox:latest
```

### Windows + WSL2

```env
ENGRAM_SANDBOX_EXECUTOR=wsl
ENGRAM_SANDBOX_WSL_DISTRO=Ubuntu
```

---

## MCP 工具配置

```env
ENGRAM_MCP_ENABLED=true
```

配置文件 `.engram/mcp_servers.yaml`：

```yaml
servers:
  freeweb:
    transport: stdio
    command: npx
    args: ["-y", "freeweb-mcp@latest"]
    enabled: true
    timeout: 300
    tools:
      include: []
      exclude: ["search_and_browse"]

fallback_chains:
  web_search:
    - freeweb:web_search
    - builtin:ddg_search

core_tools:
  - web_search
  - browse_page
```

修改后执行 `/mcp reload` 经由网关（`/mcp/servers`、`/mcp/reload`）重新加载。`CredentialSanitizer` 会在 `.engram/mcp_servers.yaml` 落盘、审计日志与回传 LLM 的报错中自动脱敏敏感凭证。

---

## 模型与 Provider 切换

### 路由链

```
researcher: [openai, qwen] → deepseek（兜尾）
reporter:   [openai, qwen] → deepseek（兜尾）
```

### 启动时指定

```bash
engram --provider openai
engram --provider qwen --model qwen-max
```

### 运行时切换

```
/model                    # 查看当前
/model openai             # 切换
/model openai gpt-4.1     # 切换 + 指定模型
```

### 支持的 Provider

| Provider | 默认模型 | 窗口 |
|----------|----------|------|
| deepseek | deepseek-v4-flash | 200K |
| openai | gpt-4.1-mini | — |
| qwen | qwen-plus | — |

---

## Docker 部署

Engram 提供 Dockerfile + docker-compose，一键部署。

### 快速启动

```bash
# 1. 复制配置
cp .env.example .env
# 编辑 .env — 填入 DEEPSEEK_API_KEY=sk-xxx 与 ENGRAM_GATEWAY_AUTH_TOKEN=replace-with-strong-token

# 2. 启动 Gateway + Postgres + Redis + 巩固 worker
docker compose up -d

# 3. 宿主机 TUI/CLI 连接容器网关（使用 ENGRAM_GATEWAY_AUTH_TOKEN 进行 Bearer 鉴权）
engram --gateway-url http://127.0.0.1:8000

# 4. 或直接启动交互式 agent 容器
docker compose run --rm agent
docker compose run --rm agent run "分析 2026 年 AI agent 趋势"
```

> 注意：`gateway` 服务在容器内绑定 `0.0.0.0:8000` 并遵循 Fail-closed 鉴权；若未设置 `ENGRAM_GATEWAY_AUTH_TOKEN`，除 `GET /health` 外所有请求均返回 `401`。

### 镜像内容

- Python 3.12 + 全部依赖（pyyaml、langchain 等）
- Node.js 20（MCP stdio server + pi coding agent）
- 默认开启：`ENGRAM_MEMORY_USE=default`、`ENGRAM_MULTIAGENT_ENABLED=true`
- 默认 Local sandbox（无需 DinD）

### 容器内 Sandbox

**默认（Local sandbox）** — agent 在 Engram 容器内执行命令，无需 DinD。

**Docker 隔离 sandbox** — agent 在独立沙箱容器中执行，需挂载 docker.sock：

```yaml
# docker-compose.yml — 取消注释：
volumes:
  - /var/run/docker.sock:/var/run/docker.sock
```

```env
# .env：
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.docker.docker_sandbox_provider:DockerSandboxProvider
ENGRAM_SANDBOX_EXECUTOR=local
```

### 数据持久化

| 宿主机路径 | 容器路径 | 内容 |
|-----------|---------|------|
| `./.engram/` | `/app/.engram/` | DB、日志、artifact、memory traces、MCP 配置 |
| `./skills/` | `/app/skills/` | 用户上传的 skill |
| `./.env` | `/app/.env` | 环境配置（Ctrl+B 面板可写回） |

---

## 配置场景

### 场景 1：轻量聊天（最小配置）

```env
DEEPSEEK_API_KEY=sk-xxx
ENGRAM_SKILL_ENABLED=false
ENGRAM_MCP_ENABLED=false
ENGRAM_SANDBOX_USE=
ENGRAM_MEMORY_USE=
ENGRAM_MULTIAGENT_ENABLED=false
```

然后 `/default` 进入轻量模式。无 sandbox、无 skill、无记忆 — 纯 LLM 对话。

### 场景 2：全功能（所有特性开启）

```env
DEEPSEEK_API_KEY=sk-xxx

# 记忆（L4 召回 + L5 自动沉淀）
ENGRAM_MEMORY_USE=default
ENGRAM_MEMORY_PHASE2_ENABLED=true
ENGRAM_MEMORY_PHASE2_TURNS=10

# Skill（L1 基础 + L2 演化 + L3 评估）
ENGRAM_SKILL_ENABLED=true
ENGRAM_SKILL_EVOLVE_ENABLED=true
ENGRAM_SKILL_EVAL_ENABLED=true
ENGRAM_SKILL_MAX_INJECT=15

# 多 Agent（specialist + L2/L3）
ENGRAM_MULTIAGENT_ENABLED=true
ENGRAM_MULTIAGENT_L2_ENABLED=true
ENGRAM_MULTIAGENT_L3_ENABLED=true

# Pi specialist（自带 DeepSeek key，无需登录）
ENGRAM_MULTIAGENT_PI_PROVIDER=deepseek
ENGRAM_MULTIAGENT_PI_API_KEY=sk-xxx

# Docker sandbox
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.docker.docker_sandbox_provider:DockerSandboxProvider
ENGRAM_SANDBOX_EXECUTOR=wsl              # Windows + WSL2

# MCP 工具
ENGRAM_MCP_ENABLED=true
```

### 场景 3：开发模式（Local sandbox，无 Docker）

```env
DEEPSEEK_API_KEY=sk-xxx
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.local.local_sandbox_provider:LocalSandboxProvider
ENGRAM_SKILL_ENABLED=true
ENGRAM_MEMORY_USE=default
ENGRAM_MULTIAGENT_ENABLED=true
```

### 场景 4：编码 Agent（pi specialist 为主）

```env
DEEPSEEK_API_KEY=sk-xxx

# Pi specialist + DeepSeek
ENGRAM_MULTIAGENT_ENABLED=true
ENGRAM_MULTIAGENT_SPECIALISTS=pi,subagent
ENGRAM_MULTIAGENT_PI_PROVIDER=deepseek
ENGRAM_MULTIAGENT_PI_API_KEY=sk-xxx

# 代码执行 sandbox
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.docker.docker_sandbox_provider:DockerSandboxProvider

# 编码 skill
ENGRAM_SKILL_ENABLED=true
ENGRAM_SKILL_MAX_INJECT=15
```

---

## 使用技巧

### 记忆系统

**观察记忆运行：**
- `.engram/memory/traces.md` — 所有记忆 trace（truth source，人类可读 Markdown）
- Journal 事件在 `.engram/logs/threads/<thread_id>/runs/<run_id>/events.jsonl` — `memory.encode`、`memory.consolidate`
- Worker actor 在 operation_log 中：`worker:{thread_id}:{turn_count}`

**调整沉淀频率：**
```env
# 更频繁（每 5 轮 — 记忆建立更快，LLM 开销更大）
ENGRAM_MEMORY_PHASE2_TURNS=5

# 更省（每 20 轮 — 更慢，更便宜）
ENGRAM_MEMORY_PHASE2_TURNS=20
```

**记忆没生效？**
1. 检查 `.env` 有 `ENGRAM_MEMORY_USE=default`
2. 检查 `.engram/memory/traces.md` 是否存在（首次 encode 时自动创建）
3. 前 N 轮无沉淀（worker 在第 N 轮才触发）
4. 召回需要已有 trace — 空库 = 无召回

### 多 Agent

**Pi specialist 没出现？**
1. `pi` CLI 已安装：`pi --version`（或 `npm install -g @earendil-works/pi-coding-agent`）
2. API key 可用：`.env` 里有 `DEEPSEEK_API_KEY`（自动检测）
3. 查看启动日志中 `[PiSpecialist]` 消息

**触发 specialist 委派：**
- Agent 自动调 `delegate_to_specialist(goal=..., success_criteria=...)` 处理子任务
- `ENGRAM_MULTIAGENT_AUTO_APPROVE=true` — 无需人工确认
- 或手动：输入"用 pi 写一个 Python 脚本..."

**Subagent vs Specialist：**
- **Subagent** = Engram 自身副本（同 LLM，隔离 context，共享 sandbox）— 适合 Engram 能力范围内的子任务
- **Specialist** = 外部 CLI agent（pi/codex/claude，各自 LLM，共享 sandbox）— 适合需要专业工具的编码任务

### Skill 系统

**只加载了 core skill？**
- 设计如此：启动时只加载 `builtin_skills/core/`（12 个）
- 其他类别通过 `/skill search <关键词>` 或 `skill_search` 工具搜索
- 安装外部 skill：`/skill install github:owner/repo`

**skill_search 返回空？**
- Skill name/description 是英文 — 用英文关键词搜索
- `skill_search("frontend")` → 找到 `frontend-design` ✅
- `skill_search("前端")` → 无匹配 ❌（子串匹配，无跨语言）

### Sandbox

**Windows + WSL2 Docker：**
```env
ENGRAM_SANDBOX_EXECUTOR=wsl
ENGRAM_SANDBOX_WSL_DISTRO=Ubuntu
```

**Sandbox 目录是空的？**
- Agent 必须写到 `/mnt/engram/user-data/`（挂载区）— DockerPathGuard 强制
- 挂载区外的文件（如 `/tmp`）在容器销毁时丢失（`--rm`）
- 查看 Windows host 上 `.engram/sandbox/aio_docker/<sandbox_id>/` 的持久化文件
- 查看 `.engram/outputs/` 的提取产物（通过 `present_files` 工具）

---

## TUI 操作指南

- **欢迎页**：居中 Logo + 输入框，首次输入后切换到对话页
- **对话页**：左侧对话区 + 底部输入框 + 状态行，宽屏显示右侧信息面板
- **Gateway-First 交互**：对话流、运行中 steer 注入（`/sessions/{id}/steer`）、`Esc` 中断取消（`/sessions/{id}/cancel`）、MCP 面板与驾驶舱面板（`Ctrl+K` / `Ctrl+O` / `Ctrl+G` / `Ctrl+U` / `Ctrl+N`）全部经由网关执行；`Ctrl+B` 设置面板与 `/guide` 明确限定为宿主机本地 `.env` 工具，不向远端网关写入配置
- **Thought 折叠**：`+ Thought: 120ms`，`/expand` 展开全文，`/thinking off` 关闭
- **复制**：按住 `Shift` 拖动选取

---

## 故障排查

### `api_key is empty for provider: deepseek`

`.env` 中 API Key 为空，至少配置一个 provider。

### Skill 模块未加载

1. `ENGRAM_SKILL_ENABLED=true`
2. `skills/` 目录存在
3. 从项目根目录启动

### MCP 工具不显示

1. `ENGRAM_MCP_ENABLED=true`
2. server `enabled: true`
3. `command` 可执行
4. `/mcp list` 查看状态，`/mcp reload` 重试

### Docker 沙箱启动失败

1. Docker daemon 运行中
2. 镜像已拉取
3. Windows + WSL2：`ENGRAM_SANDBOX_EXECUTOR=wsl`

---

## FAQ

**Q: 必须用 DeepSeek 吗？**

A: 不是。DeepSeek 是默认且作为降级兜底。可只用 OpenAI 或 Qwen，但推荐配置 DeepSeek 作为兜底。

**Q: Skill 和 MCP 工具有什么区别？**

A: Skill 是"研究过程知识"（know how），prompt 注入，不可执行。MCP 工具是"外部能力"（do something），function call，可执行。

**Q: Skill 自进化会修改我的 skill 文件吗？**

A: 会。Layer 2 启用后 `LLMMutator` 变异 skill 文本并创建新版本。`GitRatchet` 确保退化时回滚。`/skill history <name>` 查看历史。

**Q: 如何禁用高级功能做简单对话？**

A:
```env
ENGRAM_SKILL_ENABLED=false
ENGRAM_MCP_ENABLED=false
ENGRAM_SANDBOX_USE=
```
然后 `/default` 轻量模式。

**Q: 如何写自己的 Skill？**

A: 在 `skills/` 下创建子目录，含 `SKILL.md`（frontmatter + 正文）。重启或 `/skill list`。

**Q: 如何跑测试？**

A:
```bash
python -m pytest engram/backend/tests/ -q
python -m pytest engram/backend/tests/v1/unit/skill/ -q
```

---

<div align="center">

<sub>有问题？提 Issue。</sub>

</div>
