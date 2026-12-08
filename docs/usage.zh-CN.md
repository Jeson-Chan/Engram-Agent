# Engram 使用说明书

> Engram 的完整安装、配置与操作指南。
>
> **语言：** [English](usage.md) · [简体中文](usage.zh-CN.md)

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
- MCP、Skill 与记忆：`/mcp/servers`（`GET`/`POST`）、`DELETE /mcp/servers/{name}`、`POST /mcp/reload`、`/skills`、`/skills/info`、`/skills/{name}/info`、`/skills/evolve`、`/memory/stats`、`/memory/traces`（`GET`/`POST`/`DELETE`）、`POST /memory/save-turns`、`POST /memory/consolidate`

### 1. TUI 全屏应用（默认）

```bash
engram
```

| 快捷键 | 功能 |
|--------|------|
| `Ctrl+K` | 会话切换器（查看/恢复/重命名/删除/新建会话） |
| `Ctrl+O` | 运行时间线与持久化事件日志 |
| `Ctrl+G` | Memory 记忆面板（`a` 添加 / `s` 巩固 / `d` 删除 / `c` 清空） |
| `Ctrl+U` | Inspector（模型、模式、工具、能力与上下文预算） |
| `Ctrl+N` | MCP 管理面板 |
| `Ctrl+B` | 编辑本机 `.env` 设置面板（与 `/guide` 对齐） |
| `Ctrl+L` | 清空当前对话显示 |
| `Esc` | 关闭当前弹层或中断运行（3 秒内双击 Esc 回滚） |
| `Ctrl+C` | 退出 |
| `Enter` | 发送消息或命令 |
| `Ctrl+Enter` / `Alt+Enter` | 在多行输入框中插入换行 |
| `拖动` / `Shift+拖动` | 跨欢迎页与对话区选取文本（安全橙高亮）并自动复制到系统剪贴板 |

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

在 TUI 或 CLI 输入 `/` 可触发逐命令联机补全与非插入式 Usage 提示（如 `<n>`、`[topic]` 参数引导或无参命令用法提示，仅展示不自动写入输入框）。

### 基础命令

| 命令 | 说明 |
|------|------|
| `/help` | 显示所有命令与 TUI 快捷键 |
| `/guide` | 分步本机 `.env` 配置向导（按需开启功能） |
| `/lang [zh\|en]` | 实时热切换界面语言（中文 `zh` / 英文 `en`） |
| `/expand` | 展开上一轮 Thought + 工具结果（或展开最近一次 `/report` 摘要全文） |
| `/thinking on\|off` | 切换 Thought 折叠显示 |
| `/clear` | 清空 TUI 对话区显示 |
| `/exit` / `/quit` | 退出 Engram |

### 模式与预算

| 命令 | 说明 |
|------|------|
| `/expert` | 切换到 expert 模式（深度研究），下轮生效 |
| `/default` | 切换到 default 模式（轻量对话），下轮生效 |
| `/rounds <n> \| off` | 覆写单轮最大研究/工具循环次数（`n >= 1`，`off` 恢复配置默认） |
| `/effort off\|low\|medium\|high` | 设置归一化思考强度（`off` 恢复 Provider 默认） |
| `/window <n> \| off` | 覆写上下文压缩阈值窗口 token 数（`n >= 1000`，`off` 恢复自动识别） |
| `/report [topic] [--full]` | 生成当前会话报告摘要卡片（`--full` 直接输出全文 Markdown） |

### 记忆命令

| 命令 | 说明 |
|------|------|
| `/memory` | 查看 `/memory` 子命令用法 |
| `/memory save [n]` | 抽取并持久化最近 `n` 轮对话记忆（默认 `1` 轮） |
| `/memory consolidate` | 通过 Gateway 立即触发一次记忆编码与巩固 |
| `/memory stats` | 查看记忆统计（总量、hot/cold 分层、已遗忘、巩固数） |

### 模型与工具

| 命令 | 说明 |
|------|------|
| `/model` | 显示当前模型与已配置 Provider |
| `/model <provider>` | 切换 provider，下轮生效 |
| `/model <provider> <model>` | 切换 provider 并指定模型 |
| `/tools` | 列出可用工具 |
| `/thread` | 显示当前 session/thread 信息及近期 runs |
| `/prompt list` | 列出提示词模板 |
| `/prompt show <cat/name>` | 查看指定提示词模板 |
| `/prompt reload` | 清空提示词缓存并从本机 `.md` 重新加载 |

### Skill 命令

| 命令 | 说明 |
|------|------|
| `/skill` | 查看 `/skill` 用法与当前 override |
| `/skill list [query]` | 列出当前已注册激活的 skills 或按关键词过滤 |
| `/skill info [name]` | 查看全部 skill 概览表或指定 skill 的健康度与演化卡片 |
| `/skill <name>` | 强制使用指定 skill（override） |
| `/skill off` | 清除 skill override |
| `/skill evolve [<name> \| new [name] <pattern>]` | 执行一轮进化循环、进化指定 skill 或沉淀新 skill 模式 |

> 提示：发现未预加载的内置非核心 skill 请通过 Agent 的 `skill_search` 工具检索；`/skill list [query]` 用于列出/筛选当前已注册的 active skills。

### MCP 命令

| 命令 | 说明 |
|------|------|
| `/mcp` | 查看 `/mcp` 用法 |
| `/mcp list` | 列出 MCP server、传输类型、工具数与健康状态 |
| `/mcp reload` | 经由 Gateway 重新加载 MCP 配置并重连 |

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

### 启用与克制式激活机制

```env
ENGRAM_SKILL_ENABLED=true
```

Builtin 核心 skill 自动加载。用户 skill 放在 `skills/` 目录。

Engram 采用**克制式 Skill 激活**策略，避免普通闲聊被不必要的技能提示词干扰：
1. **轻量模式（`/default` / `expert_mode=False`）**：禁用自动选技能与关键词触发建议；仅在用户显式执行 `/skill <name>` 或 Agent 主动调用 `skill_search` 工具时激活对应技能。
2. **Expert 模式（`/expert` / `expert_mode=True`）**：`SkillInjectionMiddleware` 按 `run_id` 去重（`_skill_selected_run_id`），每个 Run 仅执行一次选择，不在多轮工具循环中重复选技能。
3. **LLM 精选且无盲目兜底**：`SkillSelector` 先保留 `/skill <name>` 强制定向并做质量过滤，再交由 LLM 从目录中精选强相关技能（普通闲聊返回空列表）；若无可用 LLM 或 LLM 失败/未选中，仅返回显式 override，不做 `effective_rate` top-3 盲目兜底。
4. **词边界触发匹配**：`SkillActivationMiddleware` 在 Expert 模式下使用词边界正则（`(?<![a-z0-9_])keyword(?![a-z0-9_])`）生成旁路 `skill_suggestion`，不修改 system prompt。
5. **可视化卡片**：使用 `/skill info` 查看全部技能概览表，或 `/skill info <name>` 查看双语核心技能说明、健康度指标、建议动作与近期进化/评估记录。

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

> Core 类自动加载，其余类别可通过 Agent 的 `skill_search` 工具按需发现（`/skill list [query]` 可列出/筛选当前已注册的 active skills）。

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
| `ENGRAM_MEMORY_ENABLE_EXTRACT` | after_model 实时抽取 | `false` |
| `ENGRAM_MEMORY_TOKEN_BUDGET` | 召回注入 token 预算 | `2000` |
| `ENGRAM_MEMORY_PHASE2_ENABLED` | L5 自动沉淀 worker | `false` |
| `ENGRAM_MEMORY_PHASE2_TURNS` | 每 N 轮触发沉淀 | `3` |

### 工作原理

1. **召回（L4）** — 每次 `before_model`，MemoryMiddleware 通过 BM25 检索相关记忆，注入为 per-call HumanMessage（保护 prompt caching）。
2. **主动写入与管理（`save_memory` + `/memory` + `Ctrl+G`）** — 除后台自动沉淀外，Agent 可直接调用内置 `save_memory(content, memory_type, importance)` 工具记住用户偏好/事实/流程；用户也可随时执行 `/memory save [n]`、`/memory consolidate`、`/memory stats`，或在 TUI 按 `Ctrl+G` 打开记忆面板（`a` 添加 / `s` 立即巩固 / `d` 删除选中 / `c` 清空当前用户分区）。以上均通过 Gateway 端点（`POST /memory/traces`、`POST /memory/save-turns`、`POST /memory/consolidate`、`GET /memory/stats`、`GET`/`DELETE /memory/traces`）执行。
3. **沉淀（L5）** — 每 N 轮（默认 `3`），MemoryConsolidationMiddleware 非阻塞提交任务至巩固队列：
   - **配置 Redis（`ENGRAM_REDIS_URL`）时**：任务写入 Redis Stream 消费组（`consolidators`，由 `consolidation_worker` 消费），消费者异常崩溃重启后自动认领未 ACK 任务（`reclaim_pending`），超最大重试上限后写入死信审计流并 ACK。
   - **未配置 Redis（进程内 `MemoryWorker` 内存队列）时**：正常退出时通过 `shutdown(timeout=...)` 排空队列中既有任务；**若进程发生非正常崩溃，内存队列中尚未消费的巩固任务会丢失**（明确数据丢失窗口承诺）。需要崩溃恢复保证时请配置 `ENGRAM_REDIS_URL`。
4. **持久化** — 所有 trace 存储在 `.engram/memory/traces.md`（YAML frontmatter + 正文）。
5. **衰减与一致删除** — 艾宾浩斯公式在检索时懒计算（无后台任务）；遗忘的 trace 标记 `metadata.forgotten=True` 并由 retriever 过滤。通过 `DELETE /memory/traces`（按 `trace_id`、`user_id`+`thread_id` 或 `user_id`，支持 `preview=true` 预检）可对热层（Redis）、冷层（Postgres）与 Markdown 真值源执行一致硬删除。

---

## 多 Agent

Engram 在 **Expert** 模式下默认开箱即用支持内置 **Subagent** 并行研究（`Default` 轻量模式保持精简、不挂载多 Agent 工具），同时支持按需显式启用外部 coding agent（**Specialist**：`pi`、`codex`、`claude`）。

### 默认能力与按需启用

默认配置（`ENGRAM_MULTIAGENT_ENABLED=true`）仅挂载零外部依赖的内置 `subagent`（`ENGRAM_MULTIAGENT_SPECIALISTS=subagent`），在 **Expert** 模式下自动提供 `delegate_to_subagent`：

- **隔离上下文**：通过 `context_summary` 与 `success_criteria` 传递聚焦摘要，避免父对话历史污染子代理
- **共享沙箱**：通过 `state["sandbox"]` 复用父 Agent 的 `sandbox_id`
- **并行扇出**：单轮多个 `delegate_to_subagent` 调用并行执行，受 `ENGRAM_MULTIAGENT_MAX_CONCURRENT`（默认 `3`）限制
- **流式可观测与控制**：网关推送 `subagent_start` / `subagent_progress` / `subagent_end` SSE 事件及 `15s` 保活心跳；`#exec-panel` 实时展示运行状态，`ConversationLog` 输出紧凑竖条卡片并支持 `/expand` 查看完整结果，`Esc` 可联动取消子代理；`Ctrl+U`（Inspector）与 `Ctrl+B`（设置面板）提供状态查看与本机 `.env` 配置

外部 coding specialist（`pi`、`codex`、`claude`）默认不启用，需在 `ENGRAM_MULTIAGENT_SPECIALISTS` 中显式指定（且 `ENGRAM_MULTIAGENT_PI_AUTO_INSTALL=false` 默认关闭自动安装）：

```env
ENGRAM_MULTIAGENT_ENABLED=true
ENGRAM_MULTIAGENT_SPECIALISTS=subagent,pi,codex,claude
```

### 配置

| 变量 | 说明 | 默认值 |
|------|------|--------|
| `ENGRAM_MULTIAGENT_ENABLED` | 多 Agent 总开关 | `true` |
| `ENGRAM_MULTIAGENT_SPECIALISTS` | 启用的 specialist 列表（逗号分隔） | `subagent` |
| `ENGRAM_MULTIAGENT_MAX_CONCURRENT` | 最大并发 Subagent 数 | `3` |
| `ENGRAM_MULTIAGENT_SUBAGENT_TOOL_GROUPS` | Subagent 工具权限组 | `core` |
| `ENGRAM_MULTIAGENT_PI_AUTO_INSTALL` | 缺失时是否自动安装 `pi` CLI | `false` |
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

> **Token 一致性说明：** `gateway` 服务在容器内绑定 `0.0.0.0:8000` 并遵循 Fail-closed 鉴权；若未设置 `ENGRAM_GATEWAY_AUTH_TOKEN`，除 `GET /health` 外所有请求均返回 `401`。在 PowerShell 中，`$env:ENGRAM_GATEWAY_AUTH_TOKEN` 仅对当前终端及子进程生效；若需从其他宿主机终端连接，请将相同的 `ENGRAM_GATEWAY_AUTH_TOKEN=...` 写入项目根目录 `.env`。变更 Token 后请执行 `docker compose up -d --force-recreate gateway`。

### 镜像内容

- Python 3.12 + 全部依赖（pyyaml、langchain 等）
- Node.js 20（MCP stdio server + pi coding agent）
- 默认开启：`ENGRAM_MEMORY_USE=default`、`ENGRAM_MULTIAGENT_ENABLED=true`
- 默认通过 `ENGRAM_SANDBOX_USE=${ENGRAM_GATEWAY_SANDBOX_USE:-}` 禁用容器沙箱，避免宿主机 `.env` 沙箱配置在 slim 容器内冲突；如需开启请设置 `ENGRAM_GATEWAY_SANDBOX_USE`

### 容器内 Sandbox

**默认（宿主机 `.env` 隔离）** — `docker-compose.yml` 使用 `ENGRAM_SANDBOX_USE=${ENGRAM_GATEWAY_SANDBOX_USE:-}`，防止宿主机 `.env` 中的 `DockerSandboxProvider` 或路径覆写导致容器启动失败。如需在容器内启用 Local 沙箱，可显式设置 `ENGRAM_GATEWAY_SANDBOX_USE=engram.backend.agents.sandbox.local.local_sandbox_provider:LocalSandboxProvider`。

**Docker 隔离 sandbox** — agent 在独立沙箱容器中执行，需挂载 `docker.sock` 并设置 `ENGRAM_GATEWAY_SANDBOX_USE`：

```yaml
# docker-compose.yml — 取消注释：
volumes:
  - /var/run/docker.sock:/var/run/docker.sock
```

```env
# .env（或当前 shell 环境变量）：
ENGRAM_GATEWAY_SANDBOX_USE=engram.backend.agents.sandbox.docker.docker_sandbox_provider:DockerSandboxProvider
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
ENGRAM_MEMORY_PHASE2_TURNS=3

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

**Subagent 委派（Expert 模式）：**
- 当 `ENGRAM_MULTIAGENT_ENABLED=true` 时，仅在 **Expert** 模式下自动启用（`Default` 轻量模式保持精简、不挂载 `delegate_to_subagent`）
- Agent 调用 `delegate_to_subagent(goal=..., context_summary=..., success_criteria=...)`，并按 `ENGRAM_MULTIAGENT_MAX_CONCURRENT`（默认 `3`）并行调度子代理
- `#exec-panel` 实时展示运行中子代理与心跳保活（`15s`），`ConversationLog` 展示紧凑起止卡片并支持 `/expand` 展开全文，`Esc` 支持取消传播，`Ctrl+U` / `Ctrl+B` 可查看状态与修改配置

**按需启用外部 Specialist（`pi` / `codex` / `claude`）：**
1. 在 `ENGRAM_MULTIAGENT_SPECIALISTS` 中显式配置（如 `ENGRAM_MULTIAGENT_SPECIALISTS=pi,subagent`）
2. 确认已安装对应 CLI（如 `pi --version`，或 `npm install -g @earendil-works/pi-coding-agent`；默认 `ENGRAM_MULTIAGENT_PI_AUTO_INSTALL=false`）
3. API key 可用：`.env` 中有 `DEEPSEEK_API_KEY`（自动检测）或 `ENGRAM_MULTIAGENT_PI_API_KEY`
4. Agent 自动调 `delegate_to_specialist(goal=..., success_criteria=...)` 处理编码子任务（`ENGRAM_MULTIAGENT_AUTO_APPROVE=true` 无需人工确认）

**Subagent vs Specialist：**
- **Subagent** = Engram 自身副本（同 LLM，通过 `context_summary` + `success_criteria` 隔离上下文，共享 sandbox，默认 `core` 工具组）— Expert 模式默认启用
- **Specialist** = 外部 CLI agent（`pi`/`codex`/`claude`，各自 LLM，共享 sandbox）— 通过 `ENGRAM_MULTIAGENT_SPECIALISTS` 按需开启

### Skill 系统

**只加载了 core skill？**
- 设计如此：启动时只加载 `builtin_skills/core/`（12 个）
- 其他类别通过 Agent 的 `skill_search` 工具按需搜索（`/skill list [query]` 可列出/筛选当前已注册的 active skills）
- 自定义 skill 放在 `skills/<name>/SKILL.md`，重启或运行 `/skill list` / `/skill info <name>` 查看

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

Engram TUI 采用 **Industrial Brutalism（工业野兽派）** 视觉语言：`#0E0F10` 碳黑底色、`#17191C` 混凝土卡片表面、`#EA580C` / `#F97316` 安全橙强调色、锐角 90° 边框、零动画过渡，以及纯字符 Industrial Stencil `ENGRAM` 标志。

- **始终进入欢迎页 + `Ctrl+K` 恢复会话**：启动固定停留在欢迎页并聚焦 `#welcome-input`，直接输入回车即可开启全新对话；随时按 `Ctrl+K` 可打开 `SessionSwitcher` 查看并恢复已有网关会话。
- **对话页与 `SpecHeader`**：顶部 2 行 `SpecHeader` 左侧仅展示当前会话标题，右侧展示 `[ONLINE]`/`[RECONNECTING]`/`[OFFLINE]`、模式（`[DEFAULT]`/`[EXPERT]`）、语言（`[ZH]`/`[EN]`）与快捷键徽章。
- **实时 `#exec-panel` 与 `SidePanel`**：运行中 `#exec-panel` 实时显示 `Round X/Y · thinking…` 轮次与当前工具进度及 `Esc cancel` 提示；终端宽度 ≥160 列时右侧展开硬件规格表风格 `SidePanel`（`01 // GATEWAY`、`02 // CONTEXT`、`03 // SANDBOX`、`04 // MCP`）。
- **中英文热切换与统一设置面板**：执行 `/lang [zh|en]` 可在不重启的情况下热刷新欢迎页、`SpecHeader`、状态栏、`SidePanel` 与命令描述并写回 `.env`；`Ctrl+B` 打开与 `/guide` 字段对齐的本机 `.env` 统一编辑面板（支持 LLM Provider、Tavily、Skill、MCP、Sandbox 与长期记忆/Redis/Postgres 配置）。
- **Gateway-First 交互**：对话流、运行中 steer 注入（`/sessions/{id}/steer`）、`Esc` 中断取消（`/sessions/{id}/cancel`）、MCP 面板与驾驶舱面板（`Ctrl+K` / `Ctrl+O` / `Ctrl+G` / `Ctrl+U` / `Ctrl+N`）全部经由网关执行；`Ctrl+B` 设置面板与 `/guide` 明确限定为宿主机本地 `.env` 工具，不向远端网关写入配置。
- **Thought 折叠**：`+ Thought: 120ms`，`/expand` 展开全文（或展开 `/report` 摘要全文），`/thinking off` 关闭。
- **复制**：支持直接拖动或 `Shift+拖动` 跨欢迎页与对话区选取文本（安全橙高亮），松开鼠标即自动写入系统剪贴板（原生 OS 剪贴板 + OSC 52，同时兼容终端原生选区）；按 `Esc` 清除当前选区。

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

A: 会。Layer 2 启用后 `LLMMutator` 变异 skill 文本并创建新版本。`GitRatchet` 确保退化时回滚。运行 `/skill info <name>` 可查看近期进化与健康度指标。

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
