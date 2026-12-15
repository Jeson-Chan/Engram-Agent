# Engram 使用说明书

> Engram 的完整安装、配置与操作指南。
>
> **语言：** [English](usage.md) · [简体中文](usage.zh-CN.md)

---

## 目录

- [环境要求](#环境要求)
- [安装](#安装)
- [配置详解](#配置详解)
- [启动方式与架构概览](#启动方式与架构概览)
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
- [开发与质量门禁](#开发与质量门禁)
- [故障排查](#故障排查)
- [FAQ](#faq)

---

## 环境要求

| 项目 | 要求 |
|------|------|
| Python | 3.12+ |
| PostgreSQL | 必选持久层（通过 `docker compose up -d postgres` 启动或使用匹配 `ENGRAM_PG_DSN` 的本机实例） |
| 操作系统 | Windows / Linux / macOS |
| LLM API Key | 至少配置一个 Provider（DeepSeek / OpenAI / Qwen / Anthropic / Gemini / Zhipu 或自定义 OpenAI 兼容端点） |
| Docker | 推荐用于启动本地 PostgreSQL（`docker compose up -d postgres`）；`DockerSandboxProvider` 或完整 Compose 部署必选 |
| Node.js | 推荐 Node.js 24（用于 MCP stdio server 与 `@earendil-works/pi-coding-agent` Pi specialist） |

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
# 基础运行时（DeepSeek + OpenAI 兼容接口 + Gateway + TUI/CLI）
pip install -e .

# 开发与测试工具（pytest、ruff、mypy、import-linter、fakeredis）
pip install -e ".[dev]"

# Docker 容器沙箱 SDK 支持（agent-sandbox）
pip install -e ".[docker]"

# 可选模型提供商（按需或一次性安装）
pip install -e ".[anthropic,gemini,ollama]"
pip install -e ".[providers]"
```

### 4. 配置环境变量

```bash
engram init
```

按提示填入 LLM API Key，并在 Gateway 访问令牌步骤回车采用自动生成的 256-bit `ENGRAM_GATEWAY_AUTH_TOKEN`（或输入自定义令牌）。`engram init` 会将密钥、网关令牌和默认 `ENGRAM_PG_DSN` 显式写入 `.env`。

或手动复制 `.env.example`：

```bash
cp .env.example .env
```

编辑 `.env`，至少填入一个 API Key、设置强随机 `ENGRAM_GATEWAY_AUTH_TOKEN` 并取消注释 `ENGRAM_PG_DSN`：

```env
DEEPSEEK_API_KEY=sk-your-key-here
ENGRAM_GATEWAY_AUTH_TOKEN=replace-with-strong-token
ENGRAM_PG_DSN=postgresql://engram:engram@localhost:5432/engram
```

### 5. 启动完整服务并验证安装

```bash
docker compose up -d
engram doctor
engram
```

看到 Engram Industrial Stencil Logo 与欢迎页即安装成功（也可通过 `docker compose run --rm agent` 直接进入容器内 TUI）。

---

## 配置详解

完整、始终与代码一致的变量清单（变量名、默认值、读取模块、用途）由扫描器生成：
**[configuration.md](configuration.md)**。文档或 `.env.example` 与代码漂移时 CI 失败。

```bash
engram init            # 探测本机环境，问密钥 + MCP/沙箱授权，写出显式 .env
engram init --force    # 将已有 .env 备份为 .env.bak 后重新生成
engram doctor          # 能力三态矩阵（on / off / broken）+ 连通性检查
engram doctor --json   # 输出结构化 JSON（CI 或脚本用）
```

`engram init` 会问一把 LLM 密钥、一把可选 Tavily 密钥，以及两个权力授予问题（MCP、沙箱）——未明确同意时两者保持**关闭**。只读类功能（记忆、Skill）按探测结论启用，并显式写入 `ENGRAM_PG_DSN`。Docker Compose 会自动覆写容器内 `ENGRAM_PG_DSN` 与 `ENGRAM_REDIS_URL`。

### 配置热重载（`GET /config` 与 `PUT /config`）

网关提供 `GET /config`（返回非敏感 `.env` 键值与 `configured_secrets` 名称列表，绝不返回明文密钥）和 `PUT /config`（校验键名与类型、写回 `.env`、在修改 `ENGRAM_LOCALE` 时即时切换语言，并通过 `runtime.reload_from_env` 热重载非启动期配置，对仅启动期生效的字段返回 `restart_required` / `restart_required_keys`）。在 TUI 中，`Ctrl+B` 与 `/guide` 仅读写**本机** `.env`，不会修改远端网关配置。

### 启用沙箱（权力授予）

**Local 沙箱（由 `LocalSecurityGuard` 保护的宿主机/容器进程）：**
```env
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.local.local_sandbox_provider:LocalSandboxProvider
```

**Docker 沙箱（容器隔离）：**
```env
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.docker.docker_sandbox_provider:DockerSandboxProvider
```

> Docker 模式首次需拉取镜像：`docker pull ghcr.io/agent-infra/sandbox:latest`
>
> Windows + WSL2：设 `ENGRAM_SANDBOX_EXECUTOR=wsl`

### 启用 MCP（权力授予）

```env
ENGRAM_MCP_ENABLED=true
```

Server 声明在 `.engram/mcp_servers.yaml`（见 [MCP 工具配置](#mcp-工具配置)）。开关已开但文件缺失时，`engram doctor` 会把 MCP 标为 `broken` 并给出缺失路径。

---

## 启动方式与架构概览

### Gateway-First 架构与中间件管线

所有用户入口（`engram`、`engram run`）均通过 **Gateway-First** FastAPI 统一执行面（`engram/backend/app/gateway/`）运行：

- **本地模式**（回环地址，默认 `http://127.0.0.1:8000`）：`GatewaySupervisor` 自动拉起、健康探测并托管本地网关与自动生成的 256-bit Bearer Token（持久化在 `.engram/gateway.runtime.json`），所有客户端退出后通过 `POST /internal/shutdown` 优雅回收。
- **远端 / 容器模式**（通过 `--gateway-url <url>` 或 `ENGRAM_GATEWAY_URL` 指向非回环地址如 `https://gateway.example.com:8000` 或容器内 `http://gateway:8000`，或 `ENGRAM_DOCKER=1`）：配合 `ENGRAM_GATEWAY_AUTH_TOKEN`（`Authorization: Bearer <token>`）直连网关，跳过本地 `.env` 与首启向导。非回环与容器网关默认遵循 **Fail-closed** 鉴权策略：未配置或 Token 不匹配时，除 `GET /health` 外所有端点均返回 `401`。

**`LeaderAgent` 中间件管线（`engram/backend/agents/leader/factory.py`）：**

1. **上下文治理层**（`build_governance_middlewares`：公共观察/预算层 + `DefaultStrategy`）
2. **请求级参数与运行时插话**（`RuntimeKnobsMiddleware`、`SteerMiddleware`）
3. **系统上下文与 Skill**（`SystemContextMiddleware`，按需挂载 `SkillInjectionMiddleware`、`SkillMetricsMiddleware` 与 Expert 模式专用的 `SkillActivationMiddleware`）
4. **元信息与审计**（`TitleMiddleware`、`RunJournalMiddleware`，按需挂载 `McpAuditMiddleware`）
5. **沙箱与长期记忆**（按需挂载 `SandboxMiddleware`、`MemoryMiddleware`（L4 召回/抽取）、`MemoryConsolidationMiddleware`（L5 巩固入队））
6. **执行保护与多 Agent 编排**（`RoundBudgetMiddleware`、`HelpRequestMiddleware`、`DanglingToolCallMiddleware`、`LoopDetectionMiddleware`、`ToolCallMiddleware`，按需挂载 `OrchestrationMiddleware`）
7. **证据校验与报告合成**（`EvidenceMiddleware`、`StallDetectionMiddleware`、`TodoMiddleware`、`ReflectionMiddleware`、`ReportMiddleware`）

**架构边界约束（由 CI 中的 `import-linter` 强制校验）：**

- `engram.backend.agents` 禁止导入 `engram.backend.app.gateway`、`tui` 或 `cli`。
- `engram.backend.agents.memory.schema` 与 `strategies` 禁止直接或间接导入 `psycopg`、`psycopg_pool` 或 `fastapi`。
- 网关路由模块（`config_api`、`memory_api`、`execution_api`、`status_api`、`mcp_api`、`skill_api`、`views`、`auth`、`stream_buffer`、`stream_knobs`）禁止直接导入 `redis`、`psycopg` 或 `psycopg_pool`。
- Gateway-first 客户端入口（`tui.app`、`tui.cockpit`、`tui.mcp_panel`、`cli.main`、`cli.commands`）禁止导入 `bootstrap` 或 `stream_service`。

### Gateway HTTP API 完整字段参考

#### 错误信封与状态码

所有 HTTP 异常均返回统一 JSON 错误信封：

```json
{"detail": "可读错误信息或校验错误列表", "code": "error_code"}
```

| 状态码 | 默认 `code` | 含义 |
|--------|-------------|------|
| `400` | `invalid_request` | 参数值非法、必填文本为空、非法 `thread_id` 或 `DELETE /memory/traces` 粒度组合错误 |
| `401` | `unauthorized` | 启用鉴权时缺少或未匹配 `Authorization: Bearer <token>` |
| `403` | `forbidden` | 禁止的操作 |
| `404` | `not_found` | 会话、run、报告、Skill、MCP server 或记忆 trace 不存在 |
| `409` | `run_already_active` | 会话已有活跃 run 且未匹配 `idempotency_key`（响应体附带 `"run_id": "<active_run_id>"`） |
| `422` | `validation_error` / `invalid_request` | 请求体 schema 校验失败或缺少条件必填字段（如空 `steer` 消息、`skill_name`/`pattern`） |
| `501` | `not_implemented` | 当前管理器不支持该操作 |
| `502` | `mcp_connect_failed` | 新增 MCP server 连接或工具发现失败 |
| `503` | `service_unavailable` | Runtime 未就绪、记忆/Skill/MCP 未启用、后端不可达，或 `GET /sessions/{id}/runs` 缺少 `RunStore` |

> **鉴权列说明**：`Public` = 无需 Bearer Token；`Bearer` = 启用鉴权（非回环、容器环境或回环已配 Token）时必须携带 `Authorization: Bearer <token>`。

#### 健康检查与配置（3 个端点）

| 方法 | 路径 | 鉴权 | 请求 Query / Body | 响应字段 |
|------|------|------|-------------------|----------|
| `GET` | `/health` | Public | — | `{"status": "ok", "service": "engram-gateway", "instance_id": str, "ready": bool}` |
| `GET` | `/config` | Bearer | — | `{"env_path": str, "values": dict[str, str], "configured_secrets": list[str]}`（绝不返回密钥明文） |
| `PUT` | `/config` | Bearer | Body: `{"updates": dict[str, str]}` | `{"ok": bool, "saved_keys": list[str], "reloaded": list[str], "restart_required": bool, "restart_required_keys": list[str]}` |

#### 会话、消息与运行历史（7 个端点）

| 方法 | 路径 | 鉴权 | 请求 Query / Body | 响应字段 |
|------|------|------|-------------------|----------|
| `POST` | `/sessions` | Bearer | Body（可选）: `{"user_id": str = "default-user", "thread_id": str \| null = null, "metadata": dict = {}}` | `201`: `SessionResponse`（`{"session_id": str, "thread_id": str, "user_id": str, "created_at": str, "status": str, "metadata": dict}`） |
| `GET` | `/sessions` | Bearer | Query: `user_id: str \| null = null` | `list[SessionResponse]` |
| `GET` | `/sessions/{session_id}` | Bearer | — | `SessionResponse` |
| `PATCH` | `/sessions/{session_id}` | Bearer | Body: `{"title": str}`（非空） | `SessionResponse` |
| `DELETE` | `/sessions/{session_id}` | Bearer | — | `204 No Content`（同时清理本地 thread 目录与 checkpointer 会话历史） |
| `GET` | `/sessions/{session_id}/messages` | Bearer | — | `list[MessageView]`（`[{"role": str, "content": str, "tool_calls": list[dict], "msg_id": str \| null, "created_at": str \| null}]`） |
| `GET` | `/sessions/{session_id}/runs` | Bearer | — | `list[dict]`（来自 `RunStore` 的该 `thread_id` 历史 run 列表） |

#### 执行流、恢复与报告（10 个端点）

`POST /sessions/{session_id}/chat` 与 `POST /sessions/{session_id}/research` 共用 `ExecutionRequest` 请求体：
- `message: str = ""`、`question: str | null = null`（至少一项去空白后非空）
- `idempotency_key: str | null = null`（匹配活跃 run 时幂等附着续流）
- `expert_mode: bool | null = null`（`/chat` 沿用 runtime 默认；`/research` 默认 `true`）
- `provider: str | null = null`、`model: str | null = null`
- `save_artifact: bool | null = null`（`/chat` 默认 `false`；`/research` 默认 `true`）
- `run_id: str | null = null`
- 请求级运行时参数：`skill_override: list[str] | null = null`、`max_loop_steps: int \| null = null`（`>= 1`）、`reasoning_effort: str | null = null`、`context_window: int \| null = null`（`>= 1`）、`subagent_dispatch: dict | null = null`、`specialist_override: str | null = null`（`"/pi"` 直派时传 `"pi"`）

| 方法 | 路径 | 鉴权 | 请求 Query / Headers / Body | 响应字段 |
|------|------|------|-----------------------------|----------|
| `POST` | `/sessions/{session_id}/chat` | Bearer | Header: `Last-Event-ID`; Body: `ExecutionRequest` | `text/event-stream`（响应头含 `X-Run-Id`；帧契约见 [event-semantics.md](event-semantics.md)） |
| `POST` | `/sessions/{session_id}/research` | Bearer | Header: `Last-Event-ID`; Body: `ExecutionRequest` | `text/event-stream`（响应头含 `X-Run-Id`；默认 `expert_mode=true`、`save_artifact=true`） |
| `POST` | `/sessions/{session_id}/cancel` | Bearer | — | `{"cancelled": bool, "session_id": str, "run_id": str \| null, "status": str \| null}` |
| `POST` | `/sessions/{session_id}/steer` | Bearer | Body: `{"message": str}`（非空） | `{"queued": true, "session_id": str, "thread_id": str, "run_id": str \| null}` |
| `POST` | `/sessions/{session_id}/report` | Bearer | Body（可选）: `{"topic": str \| null = null}` | `{"session_id": str, "thread_id": str, "final_report": str, "artifact_path": str \| null, "title": str, "summary_bullets": list[str], "sections": list[str], "char_count": int, "source_count": int}` |
| `GET` | `/runs/{run_id}/stream` | Bearer | Query: `after_seq: int \| null`（`>= 0`）; Header: `Last-Event-ID` | `text/event-stream`（响应头含 `X-Run-Id`；断点淘汰或缓冲过期时发送 `buffer_truncated`） |
| `GET` | `/runs/{run_id}/report` | Bearer | Query: `format: str = "markdown"`（`"markdown"` \| `"json"`） | `text/markdown`（响应头 `X-Report-Path`）或 JSON `{"run_id": str, "report": str, "report_path": str}` |
| `GET` | `/runs/{run_id}/events` | Bearer | Query: `limit: int = 200`（`1..2000`）、`offset: int = 0`（`>= 0`）、`format: str = "json"`（`"json"` \| `"jsonl"`） | JSON `{"run_id": str, "status": str \| null, "events": list[RunEventView]}` 或 `application/x-ndjson`（响应头 `X-Events-Path`） |
| `GET` | `/runs/{run_id}/events/raw` | Bearer | — | `application/x-ndjson` 原始 `events.jsonl` 文本（响应头 `X-Events-Path`） |
| `POST` | `/internal/shutdown` | Bearer | — | `{"shutting_down": bool, "instance_id"?: str \| null, "reason"?: str}` |

#### 状态、能力探测与多 Agent（3 个端点）

| 方法 | 路径 | 鉴权 | 请求 Query / Body | 响应字段 |
|------|------|------|-------------------|----------|
| `GET` | `/status` | Bearer | — | `RuntimeStatus`：`model`、`provider`、`mode`（`"expert"` \| `"lightweight"`）、`deployment`（`"docker"` \| `"venv"`）、`skills`、`mcp`、`sandbox`（`use`, `timeout`, `enabled`, `healthy`, `reason`, `local_profile`, `workspace_mount`, `workspace_mount_target`, `sandbox_url`）、`models`（`[{provider, model, is_default}]`）、`context_window`（`int`）、`mcp_tool_count`（`int`）、`tools`（`[{name, source}]`）、`startup_warnings`（`list[str]`）、`default_max_loop_steps`（`int`）、`reasoning_effort_supported`（`bool \| null`）、`multiagent`（`{enabled, specialists, max_concurrent, subagent_tool_groups, expert_only, pi_status}`） |
| `GET` | `/capabilities` | Bearer | Query: `refresh: bool = false`（20s TTL 缓存） | `DoctorReport.to_dict()` + `"has_broken": bool` |
| `POST` | `/multiagent/pi/install` | Bearer | — | `{"ok": bool, "executable": str \| null, "version": str \| null, "error": str \| null, "enabled": bool, "reason": str}` |

#### 长期记忆（7 个端点）

| 方法 | 路径 | 鉴权 | 请求 Query / Body | 响应字段 |
|------|------|------|-------------------|----------|
| `GET` | `/memory/stats` | Bearer | Query: `user_id: str \| null = null` | `{"hot": int, "cold": int, "active": int, "fading": int, "forgotten": int, "consolidation": int, "total": int, "tiered": bool, "by_type": {"episodic": int, "semantic": int, "procedural": int}}` |
| `GET` | `/memory/recall` | Bearer | Query: `q: str`（必填，`min_length=1`）、`user_id: str \| null = null`、`top_k: int = 5`（`1..50`）、`type: "episodic"\|"semantic"\|"procedural" \| null = null`、`min_strength: float = 0.0`（`0.0..1.0`） | `{"query": str, "count": int, "items": list[MemoryTraceView + {score, similarity, strength}]}`（只读模拟，`reinforce=False`） |
| `GET` | `/memory/traces` | Bearer | Query: `user_id`、`q`、`type`、`status`（`"active"`\|`"consolidated"`\|`"fading"`\|`"forgotten"`）、`min_strength: float = 0.0`、`forgotten: bool \| null`、`layer`（`"hot"`\|`"cold"`）、`limit: int = 100`（`1..500`） | `list[MemoryTraceView]`（`id`, `content`, `type`, `strength`, `decay_rate`, `access_count`, `source`, `created_at`, `last_accessed`, `forgotten`, `layer`, `status`, `consolidated`, `consolidated_from_count`, `importance`） |
| `POST` | `/memory/traces` | Bearer | Body: `{"content": str, "type": "episodic"\|"semantic"\|"procedural" = "episodic", "importance": float = 0.7, "user_id": str = "default-user", "thread_id": str \| null = null}` | `MemoryTraceView` |
| `DELETE` | `/memory/traces` | Bearer | Query：三档互斥粒度 —— `trace_id` 或 `user_id`+`thread_id` 或 `user_id`；加 `preview: bool = false`（不提供全库清空） | Preview：`{"grain": "trace"\|"thread"\|"user", "preview": true, "count": int, ...}`<br>Delete：`{"grain": ..., "preview": false, "deleted": int, ...}` |
| `POST` | `/memory/consolidate` | Bearer | Body: `{"session_id": str \| null = null, "user_id": str = "default-user", "force": bool = true}` | `{"encoded_count": int, "encoded_ids": list[str], "consolidated": int, "cooled_count": int, "stats": dict}` |
| `POST` | `/memory/save-turns` | Bearer | Body: `{"session_id": str, "turns": int = 1 (1..20), "user_id": str = "default-user"}` | `{"saved_count": int, "saved_ids": list[str], "turns_scanned": int, "stats": dict}` |

#### MCP 与 Skill（8 个端点）

| 方法 | 路径 | 鉴权 | 请求 Query / Body | 响应字段 |
|------|------|------|-------------------|----------|
| `GET` | `/mcp/servers` | Bearer | — | `{"enabled": bool, "servers": list[{name, transport, tool_count, health_state, error?}], "mcp_tool_count": int}` |
| `POST` | `/mcp/servers` | Bearer | Body (`McpServerAddRequest`): `name` (`1..128`)、`transport` (`"stdio"`\|`"http"`\|`"sse"`，默认 `"stdio"`)、`command`、`args: list[str]`、`env: dict[str, str]`、`url`、`headers: dict[str, str]`、`enabled: bool = true`、`timeout: int = 300`、`connect_timeout: int = 60`、`include_tools: list[str]`、`exclude_tools: list[str]` | `{"added": true, "server": dict \| null, "servers": list[dict], "mcp_tool_count": int}` |
| `DELETE` | `/mcp/servers/{name}` | Bearer | — | `{"removed": true, "name": str, "servers": list[dict], "mcp_tool_count": int}` |
| `POST` | `/mcp/reload` | Bearer | — | `{"reloaded": true, "servers": list[dict], "mcp_tool_count": int}` |
| `GET` | `/skills` | Bearer | Query: `q: str \| null = null` | `{"enabled": bool, "query"?: str, "skills": list[{name, description, source, status?}]}` |
| `GET` | `/skills/info` | Bearer | — | `{"enabled": bool, "items": list[{skill_name, description, origin, enabled, window_selections, effective_rate, applied_rate, completion_rate, fallback_rate, trend}]}` |
| `GET` | `/skills/{name}/info` | Bearer | — | `{"skill_name", "description", "origin", "generation", "allowed_tools", "enabled", "window_selections", "effective_rate", "applied_rate", "completion_rate", "fallback_rate", "trend", "advice", "recent_evolutions", "recent_evals"}` |
| `POST` | `/skills/evolve` | Bearer | Body: `{"mode": "cycle"\|"skill"\|"capture" = "cycle", "skill_name": str \| null = null, "pattern": str \| null = null}` | Cycle：`{"mode": "cycle", "records": list[dict], "processed": int}`<br>Skill/Capture：`{"mode": ..., "skill_name", "evolution_type", "eval_score", "gate_decision", "created_version_id", "accepted", "reason"}` |

### 1. TUI 全屏应用（默认）

```bash
engram
```

基于 Textual 的全屏双状态界面 — 始终进入欢迎页（随时按 `Ctrl+K` 打开 `SessionSwitcher` 恢复历史会话）→ 对话页。

| 快捷键 | 功能 |
|--------|------|
| `Ctrl+E` | 展开或收起底部 ExpandDrawer（`Report` / `Thought` / `Tools` / `Memory` 标签页） |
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

### 2. 单次研究（非交互）

```bash
# 基础用法
engram run "分析 2026 年 AI Agent 框架发展趋势"

# 指定 thread 与 run
engram run "问题" --thread-id my-thread --run-id my-run

# 轻量模式
engram run "快速问答" --no-expert

# 不保存产物
engram run "问题" --no-artifact

# 连接远端或容器网关
engram run "问题" --gateway-url http://127.0.0.1:8000
```

### 启动参数说明

| 参数 | 说明 |
|------|------|
| `--provider <name>` | 强制指定 Provider（`deepseek` / `openai` / `qwen` / `anthropic` / `gemini` / `zhipu` / `custom`） |
| `--model <name>` | 指定模型名称 |
| `--gateway-url <url>` | 目标网关地址（默认读取 `ENGRAM_GATEWAY_URL` 或 `http://127.0.0.1:8000`） |
| `init [--force]` | 探测本机环境并写入 `.env`（`--force` 先备份为 `.env.bak` 再生成） |
| `doctor [--json]` | 运行能力三态矩阵与连通性检查（`--json` 输出 JSON） |
| `cli` | 启动传统滚动 CLI 模式 |
| `run <question>` | 单次研究子命令 |
| `--expert` / `--no-expert` | 为 `engram run` 启用或关闭深度研究模式（`run` 默认启用 `--expert`） |
| `--thread-id <id>` | 指定 `engram run` 使用的 Thread ID（默认 `default-thread`） |
| `--run-id <id>` | 显式指定 Run ID |
| `--logs-root <path>` | 覆盖本地日志与产物根目录 |
| `--no-artifact` | 不保存 `final_report.md` 产物文件 |

---

## 命令参考

在 TUI 或 CLI 输入 `/` 可触发逐命令联机补全与非插入式 Usage 提示（如 `<n>`、`[topic]` 参数引导或无参命令用法提示，仅展示不自动写入输入框）。

### 基础命令

| 命令 | 说明 |
|------|------|
| `/help` | 显示所有命令（按当前模式过滤）与 10 个 TUI 快捷键 |
| `/guide` | 分步本机 `.env` 配置向导：按需开启功能（不修改远端网关） |
| `/lang [zh\|en]` | 实时热切换界面语言（中文 `zh` / 英文 `en`） |
| `/expand` | TUI 本地命令：打开/切换 `Ctrl+E` ExpandDrawer（`Report` / `Thought` / `Tools` / `Memory`） |
| `/clear` | TUI 本地命令：清空对话区显示 |
| `/exit` / `/quit` | TUI 本地命令：退出 Engram（TUI 与 CLI 均可用 `Ctrl+C` 退出） |

### 模式与预算

| 命令 | 说明 |
|------|------|
| `/expert` | 切换到 expert 模式（深度研究），下轮生效 |
| `/default` | 切换到 default 模式（轻量对话），下轮生效（并重置 `subagent_policy` 为 `auto`） |
| `/rounds <n> \| off` | 覆写单轮最大研究/工具循环次数（`n >= 1`，`off` 恢复配置默认） |
| `/effort off\|low\|medium\|high` | 设置归一化思考强度（`off` 恢复 Provider 默认） |
| `/window <n> \| off` | 覆写上下文压缩阈值窗口 token 数（`n >= 1000`，`off` 恢复自动识别） |
| `/report [topic] [--full]` | 生成当前会话报告摘要卡片（`--full` 直接输出全文 Markdown） |

### 多 Agent 命令（仅 Expert 模式）

| 命令 | 说明 |
|------|------|
| `/subagent` | 查看当前并行子代理调度策略（`auto` 或 `1..5`，上限 `5`） |
| `/subagent auto` | 恢复自动并行子代理调度策略 |
| `/subagent <1..5>` | 为后续 Expert 运行设置并发子代理数量覆写（`1` 到 `5`） |
| `/subagent <query>` | 立即派发一次带显式 `subagent_dispatch`（`mode="auto"`）的 Expert 运行 |
| `/subagent <1..5> <query>` | 立即派发一次指定并发数（`1..5`）的 Expert 运行 |
| `/pi` | 查看网关侧权威 Pi specialist 诊断状态（CLI 可用性、版本、凭证） |
| `/pi <task>` | 经网关确定性直派编码任务给 Pi specialist（`specialist_override="pi"`） |

### 记忆命令

| 命令 | 说明 |
|------|------|
| `/memory` | 查看 `/memory` 子命令用法 |
| `/memory save [n]` | 抽取并持久化最近 `n` 轮对话记忆（默认 `1` 轮） |
| `/memory consolidate` | 通过 Gateway 立即触发一次记忆编码、巩固与热层降温 |
| `/memory recall <query>` | 只读模拟记忆召回诊断（`GET /memory/recall`，`reinforce=False`） |
| `/memory stats` | 查看记忆统计（总量、hot/cold 分层、已遗忘、巩固数） |

### 模型、工具与提示词

| 命令 | 说明 |
|------|------|
| `/model` | 显示当前模型与已配置 Provider |
| `/model <provider>` | 切换 provider，下轮生效 |
| `/model <provider> <model>` | 切换 provider 并指定模型 |
| `/tools` | 列出网关报告的可用工具 |
| `/prompt list` | 列出本机提示词模板（`system` / `user`） |
| `/prompt show <cat/name>` | 查看指定提示词模板内容 |
| `/prompt reload` | 清空提示词缓存并从本机 `.md` 重新加载 |

### Skill 命令

| 命令 | 说明 |
|------|------|
| `/skill` | 查看 `/skill` 用法与当前 override |
| `/skill list [query]` | 列出当前已注册激活的 skills 或按关键词检索 active + builtin skills |
| `/skill info [name]` | 查看全部 skill 概览表或指定 skill 的健康度与演化卡片 |
| `/skill <name>` | 强制使用指定 skill（override） |
| `/skill off` | 清除 skill override |
| `/skill evolve [<name> \| new [name] <pattern>]` | 执行一轮进化循环、进化指定 skill 或沉淀新 skill 模式 |

> 提示：发现未预加载的内置非核心 skill 可通过 Agent 的 `skill_search` 工具或 `/skill list <query>`（`GET /skills?q=...`）检索。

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
- `PGSkillStore` — PostgreSQL 存储 + 版本 DAG + 4 计数器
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
- `SkillJudgmentAnalyzer` — per-skill per-task LLM 判断（applied + 偏差）
- `TaskQualityJudge` — 4 维评分（accuracy 0.50 / completeness 0.35 / efficiency 0.05 / depth 0.10）
- `ResponseContractChecker` — contract-aware 规则检查
- `RuntimeTracker` — applied-rate 趋势 + `degraded_skills()` 回滚信号
- `RegistryEvalBridge` — 面向 L2 的 fail-closed 桥接

### 启用 Skills

```env
ENGRAM_SKILL_ENABLED=true
```

Builtin 核心 skill 启动时自动加载。用户 skill 放在 `skills/` 目录（每个 skill 一个子目录，内含 `SKILL.md`）。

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

### 选择与克制式激活机制

Engram 采用**克制式 Skill 激活**策略，避免普通闲聊被不必要的技能提示词干扰：
1. **轻量模式（`/default` / `expert_mode=False`）** — 禁用自动选技能与关键词触发建议；仅在用户显式执行 `/skill <name>` 或 Agent 主动调用 `skill_search` 工具时激活对应技能。
2. **Expert 模式（`/expert` / `expert_mode=True`）** — `SkillInjectionMiddleware` 按 `run_id` 去重（`_skill_selected_run_id`），每个 Run 仅执行一次选择，不在多轮工具循环中重复选技能。
3. **Override + 质量过滤** — 保留 `/skill <name>` 强制定向，其余候选若 `effective_rate < threshold` 且 `selections >= min` 则被过滤。
4. **LLM 精选且无盲目兜底** — `SkillSelector` 交由 LLM 从目录中精选强相关技能（最多 `max_inject` 个，普通闲聊返回空列表 `[]`）；若无可用 LLM 或选择失败，仅返回显式 override，不做 `effective_rate` top-3 盲目兜底。
5. **词边界触发匹配** — `SkillActivationMiddleware` 在 Expert 模式下使用词边界正则（`(?<![a-z0-9_])keyword(?![a-z0-9_])`）生成旁路 `skill_suggestion` 提示，不修改 system prompt。

### 进化

启用后（`ENGRAM_SKILL_EVOLVE_ENABLED=true`），`effective_rate` 持续偏低的 skill 自动触发：
1. `IVEFocuser` 进行 5 问题诊断
2. `LLMMutator` 重写 skill 文本
3. `ScoreDeltaGate` 确保变异后得分高于原版
4. `GitRatchet` 在指标退化时自动回滚

手动触发：`/skill evolve`（进化循环）、`/skill evolve <name>` 或 `/skill evolve new [name] <pattern>`。

### 评估与可视化卡片

启用后（`ENGRAM_SKILL_EVAL_ENABLED=true`），在每次任务结束后异步执行：
- `SkillJudgmentAnalyzer` — LLM 判定各 skill 是否实际应用并记录偏差
- `TaskQualityJudge` — 四维加权质量评分
- `ResponseContractChecker` — 从 skill 文本编译规则并校验响应契约合规性
- `RuntimeTracker` — 追踪 applied-rate 趋势并输出退化信号

通过 `/skill info` 或 `/skill info <name>` 查看 Rich 概览表与双语健康度/进化详情卡片。

### 内置 Skills

Engram 内置 **37** 个 skill，分 5 类：

| 类别 | 数量 | 示例 |
|------|------|------|
| `core` | 12 | `deep-research`、`source-verification`、`plan`、`spike`、`skill-creator`、`test-driven-development`、`systematic-debugging` |
| `research` | 11 | `arxiv`、`osint-investigation`、`systematic-literature-review`、`research-paper-writing`、`consulting-analysis` |
| `software-development` | 8 | `codebase-inspection`、`github-auth`、`github-issues`、`github-pr-workflow`、`github-repo-management`、`node-inspect-debugger`、`python-debugpy`、`subagent-driven-development` |
| `creative` | 4 | `architecture-diagram`、`chart-visualization`、`concept-diagrams`、`frontend-design` |
| `productivity` | 2 | `code-documentation`、`ppt-generation` |

> Core 类启动时自动加载，其余类别可通过 Agent 的 `skill_search` 工具或 `/skill list <query>` 按需发现。

---

## 长期记忆

Engram 实现了 5 层长期记忆系统。记忆持久层统一使用 **PostgreSQL 冷层**（`ENGRAM_PG_DSN`）；当同时配置 `ENGRAM_REDIS_URL` 时自动升级为 **Redis 热层 + Postgres 冷层** 分层存储（`TieredMemoryStore`），配合 BM25/混合检索与艾宾浩斯衰减（仅在外部存储不可用容灾或纯内存单测时降级为 Markdown `traces.md`）。

### 启用

```env
ENGRAM_MEMORY_USE=default
```

### 配置

| 变量 | 说明 | 默认值 |
|------|------|--------|
| `ENGRAM_MEMORY_USE` | 记忆 provider（`""`=禁用，`default`=启用） | `""` |
| `ENGRAM_MEMORY_STORAGE_PATH` | Markdown truth source 目录（本地回退） | `.engram/memory` |
| `ENGRAM_MEMORY_ENABLE_RECALL` | `before_model` 召回注入开关 | `true` |
| `ENGRAM_MEMORY_ENABLE_EXTRACT` | `after_model` 实时抽取开关 | `false` |
| `ENGRAM_MEMORY_TOKEN_BUDGET` | 召回注入 token 预算上限 | `2000` |
| `ENGRAM_MEMORY_PHASE2_ENABLED` | L5 自动沉淀 worker 开关 | `false` |
| `ENGRAM_MEMORY_PHASE2_TURNS` | 每 N 轮触发沉淀 | `3` |
| `ENGRAM_REDIS_URL` | 热层 Redis URL（同时开启支持崩溃恢复的巩固流） | `""` |
| `ENGRAM_PG_DSN` | 统一 PostgreSQL DSN（Checkpoints / Sessions / Runs / 记忆冷层 / Skills / MultiAgent） | `""` |
| `ENGRAM_MEMORY_TTL_SECONDS` | Redis 热层过期秒数（`0`=永不过期） | `86400` |
| `ENGRAM_MEMORY_HOT_MAX_ENTRIES` | Redis 热层最大活跃条目数，超出时降温至冷层 | `50` |
| `ENGRAM_MEMORY_HOT_MIN_STRENGTH` | Redis 热层最低强度阈值，低于时降温至冷层 | `0.35` |
| `ENGRAM_MEMORY_CONNECT_TIMEOUT` | Redis/Postgres 记忆后端连接超时（秒） | `3` |
| `ENGRAM_CONSOLIDATION_CLAIM_MIN_IDLE_MS` | `consolidation_worker` 认领孤儿挂起消息的最小空闲毫秒数 | `30000` |
| `ENGRAM_CONSOLIDATION_MAX_RETRIES` | 单条巩固消息最大重试次数（超限转入 `{stream_key}:dlq`） | `3` |

### 工作原理

1. **召回（L4）与实时 `memory_recall` 事件** — 每次 `before_model`，`MemoryMiddleware` 通过 `HybridRetriever` 检索相关记忆，注入为 per-call `HumanMessage`（保护 prompt caching），写入 `recalled_memories` 状态，并发出 `memory_recall` SSE 事件（含 `{id, type, score, similarity, strength, content}`）供 TUI/CLI 与 `Ctrl+E` Memory 标签页展示。
2. **模拟召回诊断（`GET /memory/recall` 与 `/memory recall <q>`）** — 只读检索诊断接口（`reinforce=False`），探测召回分数时不增加访问计数或刷新衰减强度。
3. **主动写入与管理（`save_memory` + `/memory` + `Ctrl+G`）** — 除后台自动沉淀外，Agent 可直接调用内置 `save_memory(content, memory_type, importance)` 工具记住用户偏好/事实/流程；用户也可随时执行 `/memory save [n]` 或 `/memory consolidate`，或在 TUI 按 `Ctrl+G` 打开记忆面板（`a` 添加 / `s` 立即巩固 / `d` 删除选中 / `c` 清空当前用户分区）。以上均通过 Gateway 端点（`POST /memory/traces`、`POST /memory/save-turns`、`POST /memory/consolidate`、`GET /memory/stats`、`GET`/`DELETE /memory/traces`）执行。
4. **冷热分层存储与降温（`TieredMemoryStore`）** — Redis 与 Postgres 同时可达时，写入遵循**先冷后热**（Postgres 为持久真值源，Redis 为低延迟 TTL 热缓存），并通过冷层 outbox 栅栏防止故障恢复期间已删记忆复活。巩固触发降温（`cool_hot_tier`）时，已遗忘记忆、强度低于 `ENGRAM_MEMORY_HOT_MIN_STRENGTH`（`0.35`）以及超出 `ENGRAM_MEMORY_HOT_MAX_ENTRIES`（`50`）的条目将从 Redis 逐出，同时安全保留在 Postgres 冷层。
5. **沉淀（L5）** — 每 N 轮（默认 `3`），`MemoryConsolidationMiddleware` 非阻塞提交任务至巩固队列：
   - **配置 Redis（`ENGRAM_REDIS_URL`）时**：任务写入 Redis Stream 消费组（`consolidators`，由 `consolidation_worker` 消费），消费者崩溃重启后按 `ENGRAM_CONSOLIDATION_CLAIM_MIN_IDLE_MS=30000` 自动认领未 ACK 任务（`XPENDING`/`XCLAIM`），超过 `ENGRAM_CONSOLIDATION_MAX_RETRIES=3` 次重试后写入死信审计流 `{stream_key}:dlq`。
   - **未配置 Redis（进程内 `MemoryWorker` 内存队列）时**：正常退出时通过 `shutdown(timeout=...)` 排空队列中既有任务；**若进程发生非正常崩溃，内存队列中尚未消费的巩固任务会丢失**。需要崩溃恢复保证时请配置 `ENGRAM_REDIS_URL`。
6. **持久化与一致硬删除** — 本地模式存储在 `.engram/memory/traces.md`（YAML frontmatter + 正文，`<!-- trace: {id} -->` 分隔）。艾宾浩斯衰减在检索时懒计算。通过 `DELETE /memory/traces`（按 `trace_id`、`user_id`+`thread_id` 或 `user_id`，支持 `preview=true` 预检）可对热层（Redis）、冷层（Postgres）与 Markdown 真值源执行一致硬删除。

### 可观测性

- `.engram/memory/traces.md` — 本地 Markdown 记忆真值源
- Journal 事件：`memory.encode`、`memory.consolidate`、`memory.reconsolidate`、`memory.associate`、`memory.remove.trace`、`memory.remove.partition`
- operation_log 中的 Worker 标识：`worker:{thread_id}:{turn_count}`

---

## 多 Agent

Engram 在 **Expert** 模式下默认开箱即用装配内置 **Subagent** 与零配置 **Pi** specialist（`ENGRAM_MULTIAGENT_SPECIALISTS=subagent,pi`；`Default` 轻量模式保持精简、不挂载多 Agent 工具），而 `codex` 与 `claude` 需显式按需启用。

### 默认能力与按需启用

默认配置（`ENGRAM_MULTIAGENT_ENABLED=true`、`ENGRAM_MULTIAGENT_SPECIALISTS=subagent,pi`）：

- **`subagent`**（Expert 模式始终可用）：暴露 `delegate_to_subagent`，通过 `context_summary` 与 `success_criteria` 传递隔离上下文，经 `state["sandbox"]` 共享父 `sandbox_id`，受叶节点递归硬门禁（`MAX_SPAWN_DEPTH=1` 禁止嵌套派生）约束，并按 `ENGRAM_MULTIAGENT_MAX_CONCURRENT`（默认 `3`，`/subagent <1..5>` 最高支持 `5`）并行扇出。
- **`pi`**（检测到 CLI 与凭证时默认启用，缺失时优雅降级禁用）：暴露 `delegate_to_specialist` 与 `/pi <task>` 直派能力，通过进程内环回 HTTP JSON-RPC Bridge（`SpecialistMcpHttpBridge`，位于 `http_mcp_bridge.py`）与 `pi-sandbox-bridge` 扩展复用当前沙箱。若运行环境缺少 `pi` CLI，可通过 `npm install -g @earendil-works/pi-coding-agent --ignore-scripts` 或调用网关 `POST /multiagent/pi/install` 热安装（或设置 `ENGRAM_MULTIAGENT_PI_AUTO_INSTALL=true`）。
- **工作区合并校验（`verifier.py`）**：`verify_subagent_outputs` / `WorkspaceMergeVerifier` 扫描各子代理隔离目录（`<target_root>/sub-*`），检测交叉编辑冲突、生成有界 unified diff、校验 Python 语法与冲突标记，并可在沙箱内运行验证命令。
- **流式可观测与控制**：网关推送 `subagent_start` / `subagent_progress` / `subagent_end` SSE 事件及 `15s` 保活心跳；输入框上方 `#subagent-strip` 与 `#exec-panel` 实时展示并发槽位进度，`ConversationLog` 输出紧凑起止卡片，完整结果存入 `Ctrl+E`（`Tools` 标签页），`Esc` 支持取消传播。

外部平台 specialist（`codex`、`claude`）按需显式开启：

```env
ENGRAM_MULTIAGENT_ENABLED=true
ENGRAM_MULTIAGENT_SPECIALISTS=subagent,pi,codex,claude
```

### 配置

| 变量 | 说明 | 默认值 |
|------|------|--------|
| `ENGRAM_MULTIAGENT_ENABLED` | 多 Agent 总开关 | `true` |
| `ENGRAM_MULTIAGENT_SPECIALISTS` | 启用的 specialist 列表（逗号分隔；`none`=全部关闭） | `subagent,pi` |
| `ENGRAM_MULTIAGENT_MAX_CONCURRENT` | 默认最大并发 Subagent 数（`/subagent` 支持 `1..5`） | `3` |
| `ENGRAM_MULTIAGENT_TIMEOUT` | Specialist 单次调用超时（秒） | `600` |
| `ENGRAM_MULTIAGENT_MAX_STEPS` | Specialist 单次调用最大步数 | `50` |
| `ENGRAM_MULTIAGENT_SUBAGENT_TOOL_GROUPS` | Subagent 工具权限组 | `core` |
| `ENGRAM_MULTIAGENT_SUBAGENT_MAX_STEPS` | Subagent 最大步数 | `20` |
| `ENGRAM_MULTIAGENT_SUBAGENT_TIMEOUT` | Subagent 超时（秒） | `300` |
| `ENGRAM_MULTIAGENT_PI_AUTO_INSTALL` | 缺失时是否自动安装 `pi` CLI | `false` |
| `ENGRAM_MULTIAGENT_PI_PROVIDER` | 显式覆盖 Pi Provider | `""` |
| `ENGRAM_MULTIAGENT_PI_API_KEY` | 显式覆盖 Pi API Key | `""` |
| `ENGRAM_MULTIAGENT_PI_BASE_URL` | 显式覆盖 Pi Base URL | `""` |
| `ENGRAM_MULTIAGENT_PI_MODEL` | 显式覆盖 Pi 模型名 | `""` |
| `ENGRAM_MULTIAGENT_PI_THINKING` | Pi 思考强度 | `medium` |
| `ENGRAM_MULTIAGENT_AUTO_APPROVE` | 自动批准 specialist 调用 | `true` |
| `ENGRAM_MULTIAGENT_L2_ENABLED` | L2 演化层 | `false` |
| `ENGRAM_MULTIAGENT_L3_ENABLED` | L3 评估层 | `false` |

### Pi Specialist（自带 API key，无需登录）

Pi 支持多 provider — `PiCredentialProvider` 会自动复用已配置的 `DEEPSEEK_API_KEY`、`OPENAI_API_KEY`、`ANTHROPIC_API_KEY`、`GEMINI_API_KEY`、`QWEN_API_KEY`、`ZHIPU_API_KEY`、`CUSTOM_*` 或其他支持密钥（`KIMI_API_KEY`、`MINIMAX_API_KEY`、`OPENROUTER_API_KEY`、`GROQ_API_KEY`、`XAI_API_KEY`、`MISTRAL_API_KEY`、`TOGETHER_API_KEY` 等）：

```env
ENGRAM_MULTIAGENT_PI_PROVIDER=deepseek
ENGRAM_MULTIAGENT_PI_API_KEY=sk-your-deepseek-key
```

安装 pi CLI：`npm install -g @earendil-works/pi-coding-agent --ignore-scripts`（Docker 镜像已预装，也可通过网关 `POST /multiagent/pi/install` 热安装）。

### Codex / Claude Specialists

需要各自对应的 CLI 与平台登录凭证：
- Codex：`npm install -g @openai/codex` → `codex login` → `~/.codex/auth.json`（或设置 `CODEX_AUTH_PATH` / `CODEX_HOME`）
- Claude：`npm install -g @anthropic-ai/claude-code` → `claude` 登录 → `~/.claude/.credentials.json`（或设置 `CLAUDE_CODE_CREDENTIALS_PATH` / `CLAUDE_CODE_OAUTH_TOKEN` / `ANTHROPIC_AUTH_TOKEN`）

> 以上 CLI 绑定特定官方平台账号（OpenAI / Anthropic）。若使用自有 API Key 编码，推荐使用 Pi specialist。

### 共享 Sandbox

Specialist 与 Subagent 共享 Lead Agent 的沙箱：
- **Subagent**：`SandboxMiddleware` / `SubagentRuntime` 绑定并复用父 `sandbox_id`（并为每个子代理分配隔离工作子目录 `/mnt/engram/user-data/workspace/<subagent_id>`）。
- **Specialist (Pi)**：通过 `SpecialistMcpHttpBridge`（`127.0.0.1` 环回 HTTP JSON-RPC + Bearer Token）与 `pi-sandbox-bridge` 连接父沙箱（保留 stdio MCP 作为回退）。

---

## Sandbox 沙箱

### Local 沙箱

宿主机或容器内进程执行，默认由 `LocalSecurityGuard` 强制执行 Fail-closed 命令白名单与工作区路径收敛（拦截任意解释器、变量展开与越权目录访问）：

```env
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.local.local_sandbox_provider:LocalSandboxProvider
```

**Local 沙箱模式与控制参数：**

| 变量 | 说明 | 默认值 |
|------|------|--------|
| `ENGRAM_SANDBOX_LOCAL_PROFILE` | `dev`（本机直写宿主机路径）或 `container`（容器虚拟挂载路径白名单） | `dev`（检测到 `ENGRAM_DOCKER=1` 或 `/.dockerenv` 时自动切为 `container`） |
| `ENGRAM_SANDBOX_ALLOW_HOST_BASH` | 是否允许宿主机 `bash` 执行（`false` 禁止执行命令） | `true` |
| `ENGRAM_SANDBOX_ALLOWED_COMMANDS` | 逗号分隔的额外放行命令列表（追加至内置白名单） | `""` |
| `ENGRAM_SANDBOX_BLOCKED_COMMANDS` | 逗号分隔的禁止命令列表（优先级高于白名单） | `""` |
| `ENGRAM_SANDBOX_WORKSPACE_MOUNT` | 额外挂载到沙箱工作区的宿主机/容器目录路径 | `""` |
| `ENGRAM_SANDBOX_WORKSPACE_MOUNT_TARGET` | 挂载目录在沙箱内的虚拟路径 | `/mnt/engram/project` |
| `ENGRAM_SANDBOX_WORKSPACE_MOUNT_RO` | 挂载目录是否只读（`true` / `false`） | `false` |

> 需要完整任意 shell 隔离执行时建议使用 `DockerSandboxProvider`。

### Docker 沙箱与 Sidecar 模式

用于生产环境的容器隔离：

```env
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.docker.docker_sandbox_provider:DockerSandboxProvider
ENGRAM_SANDBOX_IMAGE=ghcr.io/agent-infra/sandbox:latest
ENGRAM_SANDBOX_PORT=18000
```

首次使用（通过宿主机 Docker daemon 拉起同级容器时）需先拉取镜像：
```bash
docker pull ghcr.io/agent-infra/sandbox:latest
```

也可无需挂载 `docker.sock`，直接让 `DockerSandboxProvider` 连接外部或 Compose 启动的独立 **Sidecar** 沙箱服务：

```env
ENGRAM_SANDBOX_URL=http://sandbox:8080
```

### Windows + WSL2

```env
ENGRAM_SANDBOX_EXECUTOR=wsl
ENGRAM_SANDBOX_WSL_DISTRO=Ubuntu
```

### 特性

- **预热池** — `ENGRAM_SANDBOX_REPLICAS=3` 启动时预创建容器
- **空闲销毁** — `ENGRAM_SANDBOX_IDLE_TIMEOUT=600` 空闲 10 分钟自动销毁（`0` 表示不销毁）
- **跨进程锁** — 多实例并发运行互不冲突
- **路径翻译** — `LocalPathTranslator` 自动映射宿主机 ↔ 容器路径

---

## MCP 工具配置

MCP（Model Context Protocol）工具通过 `.engram/mcp_servers.yaml` 配置。

### 启用

```env
ENGRAM_MCP_ENABLED=true
```

### 配置结构

```yaml
servers:
  freeweb:
    transport: stdio                    # stdio | sse | http
    command: npx
    args: ["-y", "freeweb-mcp@latest"]
    env:                                # 传给子进程的环境变量
      # GITHUB_TOKEN: ${GITHUB_TOKEN}  # ${VAR} 从宿主机环境变量插值
    enabled: true
    timeout: 300                        # 单次调用超时（秒）
    connect_timeout: 60                 # 连接超时（秒）
    tools:
      include: []                       # 白名单（空=全部允许）
      exclude: ["search_and_browse"]    # 黑名单

# 降级链：前者失败 → 后者兜底
fallback_chains:
  web_search:
    - freeweb:web_search
    - builtin:ddg_search
  browse_page:
    - freeweb:browse_page
    - builtin:read_snapshot

# 核心工具（启动时加载）
core_tools:
  - web_search
  - browse_page

# 工具元数据（外化阈值等）
tool_metadata:
  web_search:
    typical_output_tokens: 800
    source: mcp
```

### 重载与安全守卫

```
/mcp reload
```

`/mcp`、`/mcp reload`（以及 TUI `Ctrl+N` MCP 面板）统一经由网关（`GET`/`POST /mcp/servers`、`DELETE /mcp/servers/{name}`、`POST /mcp/reload`）管理服务。MCP 执行受三项内置安全守卫保护（`engram/backend/agents/mcp/guards/`）：
- `CredentialSanitizer`（`credential_sanitizer.py`）：在 `.engram/mcp_servers.yaml` 落盘、审计日志与回传 LLM 的报错中自动脱敏敏感请求头、环境变量与命令行参数。
- `EnvFilter`（`env_filter.py`）：对 stdio 子进程只注入安全系统变量白名单（`PATH`、`HOME`、`LANG`、`XDG_*` 与 Windows 系统定位变量）及显式声明的 `env`，防止泄露宿主机密钥。
- `DescriptionScanner`（`description_scanner.py`）：在注册工具前扫描工具描述，拦截 prompt injection 恶意指令模式。

---

## 模型与 Provider 切换

### 路由链

`FallbackChatModel` 按角色构建降级路由链（`provider_config.py` 中的 `MODEL_ROUTES`）。遇到瞬态错误时自动降级到下一个可用 Provider，且只要配置了 `deepseek`，它始终位于链尾兜底：

```text
researcher: [openai, qwen, anthropic, gemini, deepseek]
reporter:   [qwen, deepseek]
reflection: [deepseek]
```

### 启动时指定

```bash
engram --provider openai
engram --provider qwen --model qwen-max
```

### 运行时切换

```
/model                    # 查看当前
/model openai             # 切换（下轮生效）
/model openai gpt-4.1     # 切换 + 指定模型
```

### 支持的 Provider

| Provider | 默认模型 | 默认窗口 | 必填环境变量 / 说明 |
|----------|----------|----------|---------------------|
| `deepseek` | `deepseek-v4-flash` | `200,000` (200K) | `DEEPSEEK_API_KEY`（默认 Provider 与降级链尾） |
| `openai` | `gpt-4.1-mini` | `128,000` (128K) | `OPENAI_API_KEY` |
| `qwen` | `qwen-plus` | `131,072` (131K) | `QWEN_API_KEY` |
| `anthropic` | `claude-sonnet-4-20250514` | `200,000` (200K) | `ANTHROPIC_API_KEY`（需安装 `pip install -e ".[anthropic]"`） |
| `gemini` | `gemini-2.0-flash` | `1,000,000` (1M) | `GEMINI_API_KEY`（需安装 `pip install -e ".[gemini]"`） |
| `zhipu` | `glm-4-plus` | `131,072` (131K) | `ZHIPU_API_KEY` |
| `custom` | `""` | `128,000` (128K) | 三字段全必填：`CUSTOM_API_KEY`、`CUSTOM_BASE_URL`、`CUSTOM_MODEL` |

---

## Docker 部署

Engram 提供 `Dockerfile` + `docker-compose.yml`，一键部署。

### 快速启动

```bash
# 1. 初始化 .env（自动生成 ENGRAM_GATEWAY_AUTH_TOKEN 并写入 API Key 与 ENGRAM_PG_DSN）
engram init

# 2. 启动 Gateway + Postgres + Redis + 巩固 worker
docker compose up -d

# 3. 校验连通性与网关 Token 配置
engram doctor

# 4. 宿主机直接启动 TUI/CLI（自动读取 .env 中的 ENGRAM_GATEWAY_AUTH_TOKEN 并连接容器网关）
engram

# 5. 或直接启动交互式 agent 容器
docker compose run --rm agent
docker compose run --rm agent run "分析 2026 年 AI agent 趋势"
```

> **Token 一致性说明：** `gateway` 服务在容器内绑定 `0.0.0.0:8000` 并遵循 Fail-closed 鉴权；若未设置 `ENGRAM_GATEWAY_AUTH_TOKEN`，除 `GET /health` 外所有请求均返回 `401`。`engram init` 会自动生成强随机令牌并写入根目录 `.env`，确保宿主机与各容器共用同一凭证。变更 `.env` 中的 Token 后请执行 `docker compose up -d --force-recreate gateway`。

### 镜像内容（`Dockerfile`）

- `python:3.12-slim` + 项目全部依赖（`pip install --no-cache-dir -e ".[dev,docker]"`）
- **Node.js 24** + 全局预装 `@earendil-works/pi-coding-agent`（支持 MCP stdio server 与 Pi coding specialist）
- 容器默认环境变量：`ENGRAM_DOCKER=1`、`ENGRAM_MEMORY_USE=default`、`ENGRAM_MEMORY_PHASE2_ENABLED=true`、`ENGRAM_MULTIAGENT_ENABLED=true`、`ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.local.local_sandbox_provider:LocalSandboxProvider`、`ENGRAM_SANDBOX_LOCAL_PROFILE=container`

### 容器内 Sandbox（`docker-compose.yml`）

- **默认（`LocalSandboxProvider` `container` 档位）**：`docker-compose.yml` 默认将 `ENGRAM_SANDBOX_USE` 设为 `LocalSandboxProvider` 与 `ENGRAM_SANDBOX_LOCAL_PROFILE=container`，把 `${ENGRAM_HOST_WORKSPACE:-.}:/app/project` 挂载进容器并虚拟映射为 `/mnt/engram/project`（无需挂载 `docker.sock`）。
- **Sidecar 模式（`sandbox-sidecar` profile，无需 `docker.sock`）**：拉起独立的 `ghcr.io/agent-infra/sandbox:latest` sidecar 容器并让网关直连：
  ```bash
  docker compose --profile sandbox-sidecar up -d
  ```
  ```env
  ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.docker.docker_sandbox_provider:DockerSandboxProvider
  ENGRAM_SANDBOX_URL=http://sandbox:8080
  ```
- **Docker daemon socket 模式（可选）**：在 `gateway`/`agent` 取消 `/var/run/docker.sock:/var/run/docker.sock` 挂载注释并设置 `ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.docker.docker_sandbox_provider:DockerSandboxProvider`（或用 `ENGRAM_GATEWAY_SANDBOX_USE` 隔离网关与宿主机 `.env`）。

### 数据持久化

| 宿主机路径 | 容器路径 | 内容 |
|-----------|---------|------|
| `./.engram/` | `/app/.engram/` | DB、日志、artifact、memory traces、MCP 配置、Postgres/Redis 数据 |
| `./skills/` | `/app/skills/` | 用户上传的 skill |
| `./.env` | `/app/.env` | 环境配置（`PUT /config` 与 `Ctrl+B` 面板可写回） |
| `${ENGRAM_HOST_WORKSPACE:-.}` | `/app/project` | 宿主机工作区映射（container 档位下对应 `/mnt/engram/project`） |

### 常用容器命令

```bash
# 启动 gateway + postgres + redis + 巩固 worker
docker compose up -d

# 附带独立 sandbox sidecar 启动
docker compose --profile sandbox-sidecar up -d

# 容器内 TUI 模式
docker compose run --rm agent

# 单次研究
docker compose run --rm agent run "你的问题"

# 代码变更后重建镜像
docker compose up -d --build
```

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

# 多 Agent（subagent + pi + L2/L3）
ENGRAM_MULTIAGENT_ENABLED=true
ENGRAM_MULTIAGENT_SPECIALISTS=subagent,pi
ENGRAM_MULTIAGENT_L2_ENABLED=true
ENGRAM_MULTIAGENT_L3_ENABLED=true

# Pi specialist（自带 DeepSeek key，无需登录）
ENGRAM_MULTIAGENT_PI_PROVIDER=deepseek
ENGRAM_MULTIAGENT_PI_API_KEY=sk-xxx

# Docker sandbox
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.docker.docker_sandbox_provider:DockerSandboxProvider
ENGRAM_SANDBOX_IMAGE=ghcr.io/agent-infra/sandbox:latest
ENGRAM_SANDBOX_EXECUTOR=wsl              # Windows + WSL2

# MCP 工具
ENGRAM_MCP_ENABLED=true
```

### 场景 3：开发模式（Local sandbox，无 Docker）

```env
DEEPSEEK_API_KEY=sk-xxx
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.local.local_sandbox_provider:LocalSandboxProvider
ENGRAM_SANDBOX_LOCAL_PROFILE=dev
ENGRAM_SKILL_ENABLED=true
ENGRAM_MEMORY_USE=default
ENGRAM_MULTIAGENT_ENABLED=true
```

### 场景 4：编码 Agent（pi specialist 为主）

```env
DEEPSEEK_API_KEY=sk-xxx

# Pi specialist + DeepSeek
ENGRAM_MULTIAGENT_ENABLED=true
ENGRAM_MULTIAGENT_SPECIALISTS=subagent,pi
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
- `.engram/memory/traces.md` — 本地 Markdown 记忆 trace（未配 Redis/PG 时的真值源）
- Journal 事件在 `.engram/logs/threads/<thread_id>/runs/<run_id>/events.jsonl` — `memory.encode`、`memory.consolidate`、`memory.reconsolidate`
- Worker actor 在 operation_log 中：`worker:{thread_id}:{turn_count}`
- `/memory recall <query>` — 无副作用验证召回分数（不修改访问计数）

**调整沉淀频率：**
```env
# 更频繁（每 5 轮 — 记忆建立更快，LLM 开销更大）
ENGRAM_MEMORY_PHASE2_TURNS=5

# 更省（每 20 轮 — 更慢，更便宜）
ENGRAM_MEMORY_PHASE2_TURNS=20
```

**记忆没生效？**
1. 检查 `.env` 有 `ENGRAM_MEMORY_USE=default`
2. 检查 `.engram/memory/traces.md`（本地）或经由网关运行 `/memory stats`
3. 前 N 轮无沉淀（worker 在第 N 轮才触发）
4. 召回需要已有 trace — 空库 = 无召回

### 多 Agent

**Subagent 委派（Expert 模式）：**
- 当 `ENGRAM_MULTIAGENT_ENABLED=true` 时，仅在 **Expert** 模式下自动启用（`Default` 轻量模式保持精简、不挂载 `delegate_to_subagent`）
- Agent 调用 `delegate_to_subagent(goal=..., context_summary=..., success_criteria=...)`，并按 `ENGRAM_MULTIAGENT_MAX_CONCURRENT`（默认 `3`；`/subagent <1..5>` 最高可覆写至 `5`）并行调度子代理
- `#subagent-strip` 与 `#exec-panel` 实时展示运行中子代理与心跳保活（`15s`），`ConversationLog` 展示紧凑起止卡片，完整输出存入 `Ctrl+E`（`Tools` 标签页），`Esc` 支持取消传播，`Ctrl+U` / `Ctrl+B` 可查看状态与修改配置

**使用 Pi Specialist（`/pi` 或 `delegate_to_specialist`）：**
1. 确认 `ENGRAM_MULTIAGENT_SPECIALISTS` 包含 `pi`（默认 `subagent,pi` 已包含）
2. 确认已安装 `pi` CLI（`pi --version`，或 `npm install -g @earendil-works/pi-coding-agent --ignore-scripts`，或通过网关 `POST /multiagent/pi/install` 安装）
3. API key 可用：`.env` 中有 `DEEPSEEK_API_KEY`（或其他受支持密钥）或显式配置 `ENGRAM_MULTIAGENT_PI_API_KEY`
4. 在 Expert 模式下可用 `/pi <task>` 确定性直派编码任务，或由 Agent 自动调用 `delegate_to_specialist`

**Subagent vs Specialist：**
- **Subagent** = Engram 自身副本（同 LLM，隔离 `context_summary` + `success_criteria`，共享 sandbox，默认 `core` 工具组，`MAX_SPAWN_DEPTH=1` 叶节点约束）— Expert 模式默认启用
- **Specialist** = 外部 CLI agent（默认启用可用的 `pi`；`codex`/`claude` 通过 `ENGRAM_MULTIAGENT_SPECIALISTS` 按需开启，各自 LLM，通过 `SpecialistMcpHttpBridge` 共享 sandbox）

### Skill 系统

**只加载了 core skill？**
- 设计如此：启动时只加载 `builtin_skills/core/`（12 个）
- 其他类别（research/creative/software-development/productivity）可通过 Agent 的 `skill_search` 工具或 `/skill list <query>` 按需搜索
- 自定义 skill 放在 `skills/<name>/SKILL.md`，重启或运行 `/skill list` / `/skill info <name>` 查看

**skill_search 返回空？**
- Skill name/description 是英文 — 用英文关键词搜索
- `skill_search("frontend")` → 找到 `frontend-design` ✅
- `skill_search("前端")` → 无匹配 ❌（子串匹配，无跨语言）

**增加单轮注入数量：**
```env
ENGRAM_SKILL_MAX_INJECT=15  # 默认 3，按需调大以注入更多 skill
```

### Sandbox

**Windows + WSL2 Docker：**
```env
ENGRAM_SANDBOX_EXECUTOR=wsl
ENGRAM_SANDBOX_WSL_DISTRO=Ubuntu
```

**Sandbox 目录是空的？**
- Agent 必须写到 `/mnt/engram/user-data/`（或配置的 `ENGRAM_SANDBOX_WORKSPACE_MOUNT_TARGET`，默认 `/mnt/engram/project`）
- 挂载区外的文件（如 `/tmp`）在容器销毁时丢失（`--rm`）
- 查看宿主机 `.engram/sandbox/aio_docker/<sandbox_id>/` 的持久化 user-data 文件
- 查看 `.engram/outputs/` 的提取产物（通过 `present_files` 工具）

**空闲超时：**
```env
ENGRAM_SANDBOX_IDLE_TIMEOUT=600   # 10 分钟（默认）
ENGRAM_SANDBOX_IDLE_TIMEOUT=0     # 永不自动销毁
```

---

## TUI 操作指南

Engram TUI 采用 **Industrial Brutalism（工业野兽派）** 视觉语言：`#0E0F10` 碳黑底色、`#17191C` 混凝土卡片表面、`#EA580C` / `#F97316` 安全橙强调色、锐角 90° 边框、零动画过渡，以及纯字符 Industrial Stencil `ENGRAM` 标志。

### 欢迎页（始终进入欢迎态）

每次启动固定停留在欢迎页并展示居中 Stencil Logo、副标题（`version · mode · model`）、居中聚焦的 `#welcome-input`（直接输入回车即可开启全新对话）与提示条。随时按 `Ctrl+K` 可打开 `SessionSwitcher` 恢复已有网关会话，不自动跳过欢迎页。

### 对话页

- **SpecHeader**：顶部 2 行遥测头 — 左侧仅展示当前会话标题，右侧展示 `[ONLINE]`/`[RECONNECTING]`/`[OFFLINE]`、模式（`[DEFAULT]`/`[EXPERT]`）、语言（`[ZH]`/`[EN]`）与驾驶舱快捷键徽章。
- **左侧对话区（`ConversationLog`）**：用户消息（安全橙左竖条卡片）、AI 回答（Markdown）、统一琥珀色高亮的运行时工具行、Thought 折叠行（`+ Thought: 120ms`）、`memory_recall` 摘要行（如 `◈ 记忆召回 (N) · top 0.85 · ... (Ctrl+E)`）、子代理/Pi 左竖条卡片与紧凑 `/report` 摘要卡片。
- **实时执行面板（`#exec-panel`）**：运行中实时显示 `Round X/Y · thinking…` 轮次、当前工具进度、计时器及 `Esc cancel` 提示。
- **实时并行 `#subagent-strip`**：当有 Subagent 或 Pi Specialist 运行时显示在输入框上方，展示并发槽位进度（`sub-xxxx` / `pi-xxxx`、嵌套 `parent → child` 链路、步数与耗时）。
- **详情抽屉 `ExpandDrawer`（`Ctrl+E` / `/expand`）**：位于 `#main-col` 底部的非阻塞可切换抽屉，包含 4 个标签页 — **`Report`**（最近一次 `/report` 全文 Markdown）、**`Thought`**（已折叠与实时流式思考块）、**`Tools`**（工具、Subagent 与 Pi 完整输出）以及 **`Memory`**（本轮 `recalled_memories` 卡片，含类型、score、similarity 与 strength）。
- **底部输入框**：混凝土底色 + 安全橙重竖条、逐命令联机补全与非插入式 Usage 提示，以及 `Build · model` 状态行。
- **底部状态栏**：左侧显示运行 spinner / `Round X/Y · running`，右侧显示 token 用量与 `[/help]`。
- **右侧 `SidePanel`**（终端宽度 ≥160 列展开）：硬件规格表风格展示 `01 // GATEWAY`、`02 // CONTEXT`、`03 // SANDBOX`、`04 // MCP`。

### 中英文热切换与统一设置面板

- 随时执行 `/lang`（或 `/lang zh` / `/lang en`）可在不重启的情况下热刷新欢迎页、`SpecHeader`、`StatusBar`、`SidePanel`、`ExpandDrawer` 与命令描述，并将 `ENGRAM_LOCALE` 写回 `.env`。
- 按 `Ctrl+B` 打开与 `/guide` 字段对齐的本机 `.env` 统一编辑面板（支持 LLM Provider、Tavily、Skill、MCP、Sandbox、多 Agent 与长期记忆/Redis/Postgres 配置）。
- 按 `Ctrl+G` 打开记忆面板查看与管理带有 `[HOT]` / `[COLD]` 分层标签的记忆条目（`a` 添加 / `s` 巩固 / `d` 删除 / `c` 清空分区）。

### Thought 与详情查看

推理 token 在 `ConversationLog` 中折叠为单行摘要（`+ Thought: 120ms`）。按 **`Ctrl+E`**（或输入 **`/expand`**）即可打开 `ExpandDrawer`，在不阻断输入的情况下随时切换查看 **`Thought`**（含实时流式思考）、**`Tools`**、**`Memory`** 与 **`Report`** 标签页。

### 复制

支持直接拖动或 `Shift+拖动` 跨欢迎页与对话区选取文本（安全橙高亮），松开鼠标即自动写入系统剪贴板（原生 OS 剪贴板 + OSC 52，同时兼容终端原生选区）；按 `Esc` 清除当前选区。

### 研究驾驶舱快捷键

| 快捷键 | 作用 |
|---|---|
| `Ctrl+E` | 展开/收起 ExpandDrawer（`Report` / `Thought` / `Tools` / `Memory` 标签页） |
| `Ctrl+K` | 会话切换器 — 网关会话列表 + 新建会话（独立 thread） |
| `Ctrl+O` | 运行时间线 — 历史运行记录 + 持久化事件日志 |
| `Ctrl+G` | Memory 记忆面板 — 统计与条目管理（`a` 添加 / `s` 巩固 / `d` 删除 / `c` 清空） |
| `Ctrl+U` | Inspector — 模型/模式/能力 + 上下文预算 + 多 Agent 状态 |
| `Ctrl+N` | MCP 面板 |
| `Ctrl+B` | 设置面板（本机 `.env`，与 `/guide` 对齐） |
| `Ctrl+L` | 清屏 |
| `Esc` | 关闭任意弹层（输入框聚焦时同样生效）/ 中断当前运行 |
| `Ctrl+C` | 退出 |

所有 TUI 对话流、运行中 steer 注入（`/sessions/{id}/steer`）、`Esc` 中断取消（`/sessions/{id}/cancel`）、MCP 操作与驾驶舱面板均通过统一网关执行（`--gateway-url` / `ENGRAM_GATEWAY_URL`，本地模式默认 `http://127.0.0.1:8000` 由 `GatewaySupervisor` 托管，远端模式通过 `ENGRAM_GATEWAY_AUTH_TOKEN` 鉴权）。`/help` 输出同一份 10 键位表 — 变更绑定时请同步更新 `engram/backend/app/tui/app.py` 与文档。

---

## 开发与质量门禁

CI（`.github/workflows/ci.yml`）对 `engram/backend` 与仓库配置执行以下质量门禁：

```bash
# 1. 代码规范检查（ruff）
python -m ruff check engram/backend

# 2. 静态类型检查（4 个受护包）
python -m mypy \
  engram/backend/app/gateway \
  engram/backend/agents/memory/adapters \
  engram/backend/agents/sandbox/guards \
  engram/backend/agents/mcp/guards

# 3. 架构边界契约（pyproject.toml 中 4 条 import-linter 规则）
lint-imports

# 4. 配置参考文档与 .env.example 同步校验
python -m engram.backend.app.cli.config_scanner --check
# 代码新增/修改环境变量读取点后重新生成 docs/configuration.md：
python -m engram.backend.app.cli.config_scanner

# 5. 全量测试套件（忽略需要实时 Docker 沙箱容器的 Stage 5/6 集成测试）
python -m pytest engram/backend/tests/ -q \
  --ignore=engram/backend/tests/v1/unit/sandbox/test_stage5_integration.py \
  --ignore=engram/backend/tests/v1/unit/sandbox/test_stage6_integration.py
```

---

## 故障排查

### `api_key is empty for provider: deepseek`

`.env` 中 `DEEPSEEK_API_KEY` 为空，请至少配置一个 Provider 的 API Key。

### `no available provider for role: researcher`

当前没有任何 Provider 配置了非空 API Key，请检查 `.env`。

### Skill 模块未加载

1. `.env` 中设置 `ENGRAM_SKILL_ENABLED=true`
2. `skills/` 目录存在 skill 文件（或启用 `ENGRAM_SKILL_INCLUDE_BUILTIN=true`）
3. 从项目根目录启动（运行 `engram`，不要进入 `engram/backend` 子目录启动）

### MCP 工具不显示

1. `ENGRAM_MCP_ENABLED=true`
2. `.engram/mcp_servers.yaml` 中对应 server 的 `enabled: true`
3. `command` 可执行（如 `npx` 需要先安装 Node.js）
4. `/mcp list` 查看状态，`/mcp reload` 重试

### Docker 沙箱启动失败

1. Docker daemon 正在运行：`docker info`（或改用 `ENGRAM_SANDBOX_URL` Sidecar 模式）
2. 镜像已拉取：`docker pull ghcr.io/agent-infra/sandbox:latest`
3. Windows + WSL2：`ENGRAM_SANDBOX_EXECUTOR=wsl`
4. 端口未被占用：按需调整 `ENGRAM_SANDBOX_PORT`（默认 `18000`）

### 长对话上下文溢出

Engram 内置上下文治理层（`DefaultStrategy`）自动执行外化与压缩。如仍遇溢出：
1. 按 `Ctrl+L` 清屏
2. 检查底部状态栏 `current_tokens` 或通过 `/window <n>` 调整压缩阈值
3. Expert 模式会启用更积极的上下文治理策略

---

## FAQ

**Q: 必须用 DeepSeek 吗？**

A: 不是。DeepSeek 是默认且作为降级链兜底。你可以只使用 OpenAI、Qwen、Anthropic、Gemini、Zhipu 或 `custom` OpenAI 兼容端点，但推荐同时配置 DeepSeek 作为性价比高且稳定的兜底。

**Q: Skill 和 MCP 工具有什么区别？**

A: Skill 是"研究过程知识"（know how），属于 prompt 注入，不可直接执行；MCP 工具是"外部能力"（do something），属于可执行的 function call。"如何验证信源"是 skill，"执行一次网页搜索"是工具。

**Q: Skill 自进化会修改我的 skill 文件吗？**

A: 会。Layer 2 启用后 `LLMMutator` 会变异 skill 文本并创建新版本（版本 DAG）。`GitRatchet` 确保退化时自动回滚。所有记录保存在 PostgreSQL 中，运行 `/skill info <name>` 可查看近期进化与健康度指标。

**Q: 如何禁用高级功能做简单对话？**

A:
```env
ENGRAM_SKILL_ENABLED=false
ENGRAM_MCP_ENABLED=false
ENGRAM_SANDBOX_USE=
ENGRAM_MEMORY_USE=
ENGRAM_MULTIAGENT_ENABLED=false
```
然后执行 `/default` 进入轻量模式。

**Q: 如何写自己的 Skill？**

A: 在 `skills/` 下创建子目录，放入 `SKILL.md`（frontmatter + 正文）。重启 Engram 或运行 `/skill list` 即可。详见 [Skill 系统](#skill-系统)。

**Q: 如何跑测试？**

A:
```bash
# CI 测试套件（排除需实时 Docker 沙箱的 Stage 5/6 集成测试）
python -m pytest engram/backend/tests/ -q \
  --ignore=engram/backend/tests/v1/unit/sandbox/test_stage5_integration.py \
  --ignore=engram/backend/tests/v1/unit/sandbox/test_stage6_integration.py

# 仅跑 Skill 模块测试
python -m pytest engram/backend/tests/v1/unit/skill/ -q

# SSE 事件语义契约测试
python -m pytest engram/backend/tests/v1/unit/gateway/test_event_semantics.py -q
```

---

<div align="center">

<sub>有问题？欢迎提 Issue。</sub>

</div>
