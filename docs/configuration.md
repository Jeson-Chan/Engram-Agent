# Engram 配置参考

> 本文件由扫描器自动生成，请勿手工编辑。
> 生成：`python -m engram.backend.app.cli.config_scanner`
> 校验（CI）：`python -m engram.backend.app.cli.config_scanner --check`

下表列出代码实际读取的全部环境变量。`.env.example` 只保留密钥与权力授予开关；
其余变量都有安全默认值，通常无需填写。Docker compose 路径下 DSN 与网关参数由
`docker-compose.yml` 注入，用户 `.env` 中不需要出现。

| 变量 | 默认值 | 读取模块 | 用途 |
|------|--------|----------|------|
| `ANTHROPIC_API_KEY` | — | `engram/backend/agents/config/provider_profile.py`<br>`engram/backend/agents/multiagent/credentials/pi_credential.py`<br>`engram/backend/agents/multiagent/redaction.py`<br>`engram/backend/agents/multiagent/runtimes/claude_code_runtime.py`<br>`engram/backend/agents/multiagent/runtimes/pi_runtime.py` | anthropic API 密钥 |
| `ANTHROPIC_AUTH_TOKEN` | — | `engram/backend/agents/multiagent/credentials/claude_credential.py`<br>`engram/backend/agents/multiagent/redaction.py`<br>`engram/backend/agents/multiagent/runtimes/claude_code_runtime.py` | Claude Code specialist 认证 Token |
| `ANTHROPIC_BASE_URL` | https://api.anthropic.com | `engram/backend/agents/config/provider_profile.py` | anthropic API 端点 |
| `ANTHROPIC_ENABLED` | true | `engram/backend/agents/config/provider_config.py` | 单独禁用 anthropic（false=禁用） |
| `ANTHROPIC_MODEL` | claude-sonnet-4-20250514 | `engram/backend/agents/config/provider_profile.py` | anthropic 默认模型 |
| `CLAUDE_CODE_CREDENTIALS_PATH` | — | `engram/backend/agents/multiagent/credentials/claude_credential.py`<br>`engram/backend/agents/multiagent/runtimes/claude_code_runtime.py` | Claude Code 凭证文件路径覆盖（默认 ~/.claude/.credentials.json） |
| `CLAUDE_CODE_OAUTH_TOKEN` | — | `engram/backend/agents/multiagent/credentials/claude_credential.py`<br>`engram/backend/agents/multiagent/redaction.py`<br>`engram/backend/agents/multiagent/runtimes/claude_code_runtime.py` | Claude Code OAuth 认证 Token |
| `CODEX_AUTH_PATH` | — | `engram/backend/agents/multiagent/credentials/codex_credential.py`<br>`engram/backend/agents/multiagent/runtimes/codex_runtime.py` | Codex 凭证文件路径覆盖（默认 ~/.codex/auth.json） |
| `CODEX_HOME` | — | `engram/backend/agents/multiagent/runtimes/codex_runtime.py` | Codex 主目录覆盖 |
| `CUSTOM_API_KEY` | — | `engram/backend/agents/config/provider_profile.py`<br>`engram/backend/agents/multiagent/credentials/pi_credential.py`<br>`engram/backend/app/cli/probes.py` | custom API 密钥 |
| `CUSTOM_BASE_URL` | （空） | `engram/backend/agents/config/provider_profile.py`<br>`engram/backend/agents/multiagent/credentials/pi_credential.py`<br>`engram/backend/app/cli/probes.py` | custom API 端点 |
| `CUSTOM_ENABLED` | true | `engram/backend/agents/config/provider_config.py` | 单独禁用 custom（false=禁用） |
| `CUSTOM_MODEL` | （空） | `engram/backend/agents/config/provider_profile.py`<br>`engram/backend/agents/multiagent/credentials/pi_credential.py`<br>`engram/backend/app/cli/probes.py` | custom 默认模型 |
| `DEEPSEEK_API_KEY` | — | `engram/backend/agents/config/provider_profile.py`<br>`engram/backend/agents/multiagent/credentials/pi_credential.py`<br>`engram/backend/agents/multiagent/redaction.py`<br>`engram/backend/agents/multiagent/runtimes/pi_runtime.py` | deepseek API 密钥 |
| `DEEPSEEK_BASE_URL` | https://api.deepseek.com | `engram/backend/agents/config/provider_profile.py` | deepseek API 端点 |
| `DEEPSEEK_ENABLED` | true | `engram/backend/agents/config/provider_config.py` | 单独禁用 deepseek（false=禁用） |
| `DEEPSEEK_MODEL` | deepseek-v4-flash | `engram/backend/agents/config/provider_profile.py` | deepseek 默认模型 |
| `ENGRAM_CHECKPOINT_DSN` | （空） | `engram/backend/agents/runtime/pg_checkpointer.py`<br>`engram/backend/agents/runtime/run_store.py`<br>`engram/backend/app/bootstrap.py`<br>`engram/backend/app/cli/probes.py` | LangGraph 会话状态持久层 DSN（compose 注入） |
| `ENGRAM_CHECKPOINT_SQLITE_PATH` | （空） | `engram/backend/agents/runtime/sqlite_checkpointer.py`<br>`engram/backend/app/bootstrap.py`<br>`engram/backend/app/gateway/main.py` | LangGraph 会话状态 SQLite 落盘路径（未配 PG DSN 时默认 .engram/checkpoints.db） |
| `ENGRAM_CONSOLIDATION_CLAIM_MIN_IDLE_MS` | — | `engram/backend/agents/memory/consolidation_worker.py` | 记忆巩固 Redis Stream 孤儿消息认领最小空闲毫秒数（默认 30000） |
| `ENGRAM_CONSOLIDATION_MAX_RETRIES` | — | `engram/backend/agents/memory/consolidation_worker.py` | 记忆巩固单条消息最大重试次数（超限转入失败审计流，默认 3） |
| `ENGRAM_DOCKER` | （空） | `engram/backend/agents/config/loader.py`<br>`engram/backend/agents/multiagent/installer/pi_installer.py`<br>`engram/backend/app/cli/probes.py`<br>`engram/backend/app/gateway/auth.py`<br>`engram/backend/app/tui/env_schema.py` | 容器运行环境标记（1=强制按非回环 Fail-closed 鉴权与容器探测） |
| `ENGRAM_GATEWAY_AUTH_TOKEN` | （空） | `engram/backend/app/bootstrap.py`<br>`engram/backend/app/client/gateway_supervisor.py`<br>`engram/backend/app/gateway/auth.py`<br>`engram/backend/app/gateway/entry.py` | 网关 Bearer 鉴权 Token（非回环/容器 Fail-closed 必填；本机托管自动生成） |
| `ENGRAM_GATEWAY_DB` | （空） | `engram/backend/agents/runtime/run_store.py`<br>`engram/backend/app/gateway/main.py`<br>`engram/backend/app/gateway/session_store.py` | 网关会话库路径（SQLite） |
| `ENGRAM_GATEWAY_HOST` | （空） | `engram/backend/app/bootstrap.py`<br>`engram/backend/app/gateway/__main__.py`<br>`engram/backend/app/gateway/auth.py`<br>`engram/backend/app/gateway/entry.py` | 网关监听地址（本机默认 127.0.0.1；非回环自动强制鉴权） |
| `ENGRAM_GATEWAY_INSTANCE_ID` | （空） | `engram/backend/app/gateway/entry.py` | 网关实例 ID（健康探针与托管复用校验用，默认自动生成） |
| `ENGRAM_GATEWAY_PORT` | （空） | `engram/backend/app/bootstrap.py`<br>`engram/backend/app/gateway/__main__.py`<br>`engram/backend/app/gateway/entry.py` | 网关监听端口（默认 8000） |
| `ENGRAM_GATEWAY_URL` | http://127.0.0.1:8000 / （空） | `engram/backend/app/cli/main.py`<br>`engram/backend/app/client/gateway_supervisor.py`<br>`engram/backend/app/tui/cockpit.py` | 网关执行面地址（本地默认 http://127.0.0.1:8000 并自动托管；设为远端 URL 时连接远端网关） |
| `ENGRAM_INTERNAL_LLM_TIMEOUT` | 60 | `engram/backend/agents/middlewares/reflection_middleware.py` | 内部辅助 LLM 调用超时（秒） |
| `ENGRAM_LLM_MAX_RETRIES` | 1 | `engram/backend/agents/config/provider_config.py` | LLM SDK 重试次数 |
| `ENGRAM_LLM_REQUEST_TIMEOUT` | 120 | `engram/backend/agents/config/provider_config.py` | LLM 单请求超时（秒） |
| `ENGRAM_LOCALE` | zh | `engram/backend/app/i18n.py`<br>`engram/backend/app/tui/settings_screen.py` | 界面语言（zh=简体中文 / en=English，默认 zh） |
| `ENGRAM_LOG_LEVEL` | INFO | `engram/backend/agents/memory/consolidation_worker.py` | 后台巩固 worker 日志级别（默认 INFO） |
| `ENGRAM_LOOP_DETECTION_ENABLED` | true | `engram/backend/agents/leader/factory.py` | 搜索循环保护总开关 |
| `ENGRAM_MCP_CONFIG_PATH` | .engram/mcp_servers.yaml / （表达式） | `engram/backend/agents/mcp/__init__.py`<br>`engram/backend/agents/mcp/config.py`<br>`engram/backend/app/cli/probes.py` | MCP server 配置文件路径 |
| `ENGRAM_MCP_ENABLED` | false | `engram/backend/agents/mcp/__init__.py`<br>`engram/backend/app/cli/doctor.py`<br>`engram/backend/app/tui/settings_screen.py` | MCP 总开关（权力授予，默认关闭） |
| `ENGRAM_MEMORY_CONNECT_TIMEOUT` | （空） | `engram/backend/agents/memory/adapters/pg_store.py`<br>`engram/backend/agents/memory/strategies/default/strategy.py` | 记忆后端（Postgres/Redis）连接超时秒数（默认 3） |
| `ENGRAM_MEMORY_ENABLE_EXTRACT` | false | `engram/backend/agents/config/loader.py` | 实时抽取开关（after_model） |
| `ENGRAM_MEMORY_ENABLE_RECALL` | true | `engram/backend/agents/config/loader.py` | 记忆召回开关（before_model） |
| `ENGRAM_MEMORY_HOT_MAX_ENTRIES` | 50 | `engram/backend/agents/config/loader.py`<br>`engram/backend/app/gateway/config_api.py` | 热层（Redis）最大记忆条目数，超出时降温至冷层（默认 50） |
| `ENGRAM_MEMORY_HOT_MIN_STRENGTH` | 0.35 | `engram/backend/agents/config/loader.py` | 热层（Redis）最低记忆强度阈值，低于时降温至冷层（默认 0.35） |
| `ENGRAM_MEMORY_PG_DSN` | （空） | `engram/backend/agents/memory/strategies/default/strategy.py`<br>`engram/backend/app/bootstrap.py`<br>`engram/backend/app/cli/doctor.py`<br>`engram/backend/app/cli/probes.py`<br>`engram/backend/app/demo/seed.py`<br>`engram/backend/app/tui/guide_screen.py`<br>`engram/backend/app/tui/settings_screen.py` | 记忆冷层 Postgres DSN（compose 注入） |
| `ENGRAM_MEMORY_PHASE2_ENABLED` | false | `engram/backend/agents/config/loader.py`<br>`engram/backend/app/bootstrap.py`<br>`engram/backend/app/cli/doctor.py`<br>`engram/backend/app/tui/settings_screen.py` | L5 自动沉淀（Phase 2） |
| `ENGRAM_MEMORY_PHASE2_TURNS` | 3 | `engram/backend/agents/config/loader.py`<br>`engram/backend/app/bootstrap.py`<br>`engram/backend/app/gateway/config_api.py`<br>`engram/backend/app/tui/settings_screen.py` | 自动沉淀触发轮数 |
| `ENGRAM_MEMORY_STORAGE_PATH` | .engram/memory | `engram/backend/agents/config/loader.py` | 记忆 Markdown 持久化根目录 |
| `ENGRAM_MEMORY_TOKEN_BUDGET` | 2000 | `engram/backend/agents/config/loader.py`<br>`engram/backend/app/gateway/config_api.py` | 召回注入 token 预算上限 |
| `ENGRAM_MEMORY_TTL_SECONDS` | 86400 / （空） | `engram/backend/agents/config/loader.py`<br>`engram/backend/agents/memory/adapters/redis_store.py`<br>`engram/backend/app/gateway/config_api.py` | 热层 TTL 覆盖（秒，0=永久，默认 86400） |
| `ENGRAM_MEMORY_USE` | （空） | `engram/backend/agents/config/loader.py`<br>`engram/backend/app/bootstrap.py`<br>`engram/backend/app/cli/doctor.py`<br>`engram/backend/app/tui/settings_screen.py` | 记忆主 Provider（空=禁用；default=Markdown+BM25） |
| `ENGRAM_MULTIAGENT_AUTO_APPROVE` | True | `engram/backend/agents/multiagent/config.py` | specialist 调用自动批准（默认 true） |
| `ENGRAM_MULTIAGENT_DB_PATH` | .engram/multiagent.db | `engram/backend/agents/multiagent/config.py` | MultiAgent 指标与决策 SQLite 路径（默认 .engram/multiagent.db） |
| `ENGRAM_MULTIAGENT_ENABLED` | True | `engram/backend/agents/multiagent/config.py`<br>`engram/backend/app/cli/doctor.py`<br>`engram/backend/app/tui/settings_screen.py` | MultiAgent 总开关（默认 true） |
| `ENGRAM_MULTIAGENT_HEALTH_THRESHOLD` | 0.4 | `engram/backend/agents/multiagent/config.py` | MultiAgent 健康度退化阈值（默认 0.4） |
| `ENGRAM_MULTIAGENT_L2_COOLDOWN` | 3600.0 | `engram/backend/agents/multiagent/config.py` | L2 演化冷却时间秒数（默认 3600.0） |
| `ENGRAM_MULTIAGENT_L2_CRON_HOURS` | 6.0 | `engram/backend/agents/multiagent/config.py` | L2 演化定时检查间隔小时数（默认 6.0） |
| `ENGRAM_MULTIAGENT_L2_ENABLED` | False | `engram/backend/agents/multiagent/config.py` | MultiAgent L2 自演化层开关（默认 false） |
| `ENGRAM_MULTIAGENT_L2_MODEL` | — | `engram/backend/agents/multiagent/config.py` | L2 演化与意图分析模型名（可选） |
| `ENGRAM_MULTIAGENT_L3_ENABLED` | False | `engram/backend/agents/multiagent/config.py` | MultiAgent L3 评估层开关（默认 false） |
| `ENGRAM_MULTIAGENT_L3_JUDGE_MODEL` | — | `engram/backend/agents/multiagent/config.py` | L3 LLM 评判模型名（可选） |
| `ENGRAM_MULTIAGENT_MAX_CONCURRENT` | 3 | `engram/backend/agents/multiagent/config.py`<br>`engram/backend/app/gateway/config_api.py`<br>`engram/backend/app/tui/settings_screen.py` | 单轮最大并发 Subagent 数（默认 3） |
| `ENGRAM_MULTIAGENT_MAX_STEPS` | 50 | `engram/backend/agents/multiagent/config.py` | Specialist 单次调用最大步数（默认 50） |
| `ENGRAM_MULTIAGENT_MIN_INVOKED` | 5 | `engram/backend/agents/multiagent/config.py` | 触发健康度判定最少调用次数（默认 5） |
| `ENGRAM_MULTIAGENT_PI_API_KEY` | （空） | `engram/backend/agents/multiagent/config.py`<br>`engram/backend/agents/multiagent/redaction.py`<br>`engram/backend/app/tui/settings_screen.py` | Pi specialist 独立 API 密钥（留空自动复用主模型/env 密钥） |
| `ENGRAM_MULTIAGENT_PI_AUTO_INSTALL` | False | `engram/backend/agents/multiagent/config.py` | 缺少 pi CLI 时是否自动安装（默认 false） |
| `ENGRAM_MULTIAGENT_PI_BASE_URL` | （空） | `engram/backend/agents/multiagent/config.py`<br>`engram/backend/app/tui/settings_screen.py` | Pi specialist 自定义端点 Base URL（可选） |
| `ENGRAM_MULTIAGENT_PI_MODEL` | （空） | `engram/backend/agents/multiagent/config.py`<br>`engram/backend/app/tui/settings_screen.py` | Pi specialist 指定模型名（可选） |
| `ENGRAM_MULTIAGENT_PI_PROVIDER` | （空） | `engram/backend/agents/multiagent/config.py`<br>`engram/backend/app/tui/settings_screen.py` | Pi specialist 指定 Provider（可选，如 deepseek / openai） |
| `ENGRAM_MULTIAGENT_PI_THINKING` | medium | `engram/backend/agents/multiagent/config.py`<br>`engram/backend/app/tui/settings_screen.py` | Pi specialist 思考强度（默认 medium） |
| `ENGRAM_MULTIAGENT_SPECIALISTS` | — | `engram/backend/agents/multiagent/config.py`<br>`engram/backend/app/tui/settings_screen.py` | 启用的 specialist 列表（逗号分隔，默认 subagent,pi；none=不挂载） |
| `ENGRAM_MULTIAGENT_SUBAGENT_MAX_STEPS` | 20 | `engram/backend/agents/multiagent/config.py` | Subagent 单次调用最大步数（默认 20） |
| `ENGRAM_MULTIAGENT_SUBAGENT_TIMEOUT` | 300 | `engram/backend/agents/multiagent/config.py` | Subagent 单次调用超时秒数（默认 300） |
| `ENGRAM_MULTIAGENT_SUBAGENT_TOOL_GROUPS` | — | `engram/backend/agents/multiagent/config.py`<br>`engram/backend/app/tui/settings_screen.py` | Subagent 允许的工具权限组（逗号分隔，默认 core） |
| `ENGRAM_MULTIAGENT_TIMEOUT` | 600 | `engram/backend/agents/multiagent/config.py` | Specialist 单次调用超时秒数（默认 600） |
| `ENGRAM_PG_DSN` | — | `engram/backend/agents/runtime/pg_checkpointer.py`<br>`engram/backend/agents/runtime/run_store.py` | 网关 Postgres DSN |
| `ENGRAM_PROVIDER` | （空） | `engram/backend/app/gateway/execution_api.py`<br>`engram/backend/app/gateway/views.py` | 默认 LLM Provider 覆盖（请求仅传 model 时使用） |
| `ENGRAM_REDIS_URL` | （空） | `engram/backend/agents/config/loader.py`<br>`engram/backend/app/bootstrap.py`<br>`engram/backend/app/cli/doctor.py`<br>`engram/backend/app/cli/probes.py`<br>`engram/backend/app/demo/seed.py`<br>`engram/backend/app/gateway/config_api.py`<br>`engram/backend/app/tui/guide_screen.py`<br>`engram/backend/app/tui/settings_screen.py` | 记忆热层 Redis URL（compose 注入） |
| `ENGRAM_RUNS_PG_DSN` | （空） | `engram/backend/agents/runtime/run_store.py`<br>`engram/backend/app/bootstrap.py`<br>`engram/backend/app/demo/seed.py`<br>`engram/backend/app/gateway/main.py` | Run 记录 Postgres DSN |
| `ENGRAM_SANDBOX_ALLOWED_COMMANDS` | — | `engram/backend/agents/config/loader.py`<br>`engram/backend/app/tui/settings_screen.py` | Local 沙箱额外放行命令列表（逗号分隔，追加至内置白名单） |
| `ENGRAM_SANDBOX_ALLOW_HOST_BASH` | true | `engram/backend/agents/config/loader.py`<br>`engram/backend/app/cli/doctor.py` | Local 沙箱是否允许宿主机 bash |
| `ENGRAM_SANDBOX_BIND_HOST` | 127.0.0.1 | `engram/backend/agents/sandbox/docker/local_container_backend.py` | Docker 沙箱端口映射宿主机绑定地址（默认 127.0.0.1） |
| `ENGRAM_SANDBOX_BLOCKED_COMMANDS` | — | `engram/backend/agents/config/loader.py`<br>`engram/backend/app/tui/settings_screen.py` | Local 沙箱禁止命令列表（逗号分隔，优先级高于内置白名单） |
| `ENGRAM_SANDBOX_CONTAINER_PREFIX` | engram-sandbox | `engram/backend/agents/config/loader.py` | 沙箱容器名前缀 |
| `ENGRAM_SANDBOX_EXECUTOR` | local | `engram/backend/agents/config/loader.py` | 沙箱执行环境（local / wsl） |
| `ENGRAM_SANDBOX_HOST` | localhost | `engram/backend/agents/sandbox/docker/local_container_backend.py` | Docker 沙箱访问主机名（默认 localhost；WSL/容器场景可覆盖） |
| `ENGRAM_SANDBOX_IDLE_TIMEOUT` | 600 | `engram/backend/agents/config/loader.py`<br>`engram/backend/app/gateway/config_api.py` | 沙箱空闲销毁秒数（0=不销毁） |
| `ENGRAM_SANDBOX_IMAGE` | ghcr.io/agent-infra/sandbox:latest | `engram/backend/agents/config/loader.py` | Docker 沙箱镜像 |
| `ENGRAM_SANDBOX_LOCAL_PROFILE` | dev / （空） | `engram/backend/agents/config/loader.py`<br>`engram/backend/app/cli/doctor.py`<br>`engram/backend/app/tui/settings_screen.py` | Local 沙箱模式（dev=本机开发直写本地路径 / container=容器挂载白名单） |
| `ENGRAM_SANDBOX_PORT` | 18000 | `engram/backend/agents/config/loader.py` | 沙箱容器起始端口（占用时递增） |
| `ENGRAM_SANDBOX_REPLICAS` | 3 | `engram/backend/agents/config/loader.py`<br>`engram/backend/app/gateway/config_api.py` | 沙箱预热池大小（0=不预热） |
| `ENGRAM_SANDBOX_URL` | （空） | `engram/backend/agents/config/loader.py`<br>`engram/backend/app/cli/doctor.py` | 独立 Sandbox Sidecar 服务地址（如 http://sandbox:8080） |
| `ENGRAM_SANDBOX_USE` | （空） | `engram/backend/agents/config/loader.py`<br>`engram/backend/app/cli/doctor.py`<br>`engram/backend/app/tui/settings_screen.py` | 沙箱 provider 路径（空=未授权/禁用） |
| `ENGRAM_SANDBOX_WORKSPACE_MOUNT` | （空） | `engram/backend/agents/config/loader.py`<br>`engram/backend/app/tui/settings_screen.py` | Local 沙箱额外挂载的宿主机/容器目录路径 |
| `ENGRAM_SANDBOX_WORKSPACE_MOUNT_RO` | false | `engram/backend/agents/config/loader.py` | 挂载目录是否只读（true / false，默认 false） |
| `ENGRAM_SANDBOX_WORKSPACE_MOUNT_TARGET` | /mnt/engram/project | `engram/backend/agents/config/loader.py`<br>`engram/backend/app/tui/settings_screen.py` | 挂载目录在沙箱内的虚拟路径（默认 /mnt/engram/project） |
| `ENGRAM_SANDBOX_WSL_DISTRO` | — | `engram/backend/agents/config/loader.py` | WSL 发行版名 |
| `ENGRAM_SANDBOX_WSL_USER` | — | `engram/backend/agents/config/loader.py` | WSL 执行用户 |
| `ENGRAM_SEARCH_HARD_LIMIT` | 20 | `engram/backend/agents/leader/factory.py` | 搜索硬上限（强制收尾） |
| `ENGRAM_SEARCH_SOFT_LIMIT` | 12 | `engram/backend/agents/leader/factory.py` | 搜索软上限（注入停止提醒） |
| `ENGRAM_SKILL_DB_PATH` | .engram/skills.db | `engram/backend/agents/skill/config.py` | Skill SQLite 路径 |
| `ENGRAM_SKILL_DIRS` | （空） | `engram/backend/agents/skill/config.py` | Skill 扫描目录（逗号分隔） |
| `ENGRAM_SKILL_ENABLED` | false | `engram/backend/agents/skill/config.py`<br>`engram/backend/app/cli/doctor.py`<br>`engram/backend/app/tui/settings_screen.py` | Skill 模块总开关 |
| `ENGRAM_SKILL_EVAL_ASYNC` | true | `engram/backend/agents/skill/config.py` | L3 Skill 评估是否异步执行（默认 true） |
| `ENGRAM_SKILL_EVAL_CAPTURED_MIN_SCORE` | 0.5 | `engram/backend/agents/skill/config.py` | L3 捕获新 Skill 最低质量分阈值（默认 0.5） |
| `ENGRAM_SKILL_EVAL_CONTRACT_CHECK` | true | `engram/backend/agents/skill/config.py` | L3 响应契约合规检查开关（默认 true） |
| `ENGRAM_SKILL_EVAL_DEGRADATION_DELTA` | 0.15 | `engram/backend/agents/skill/config.py` | L3 Skill 退化判定下降幅度阈值（默认 0.15） |
| `ENGRAM_SKILL_EVAL_ENABLED` | false | `engram/backend/agents/skill/config.py` | L3 Skill 评估层总开关（默认 false） |
| `ENGRAM_SKILL_EVAL_JUDGMENT_ENABLED` | true | `engram/backend/agents/skill/config.py` | L3 Skill 应用归因判断开关（默认 true） |
| `ENGRAM_SKILL_EVAL_MAX_MESSAGES_CHARS` | 80000 | `engram/backend/agents/skill/config.py` | L3 评估输入对话最大字符数上限（默认 80000） |
| `ENGRAM_SKILL_EVAL_RUNTIME_WINDOW` | 20 | `engram/backend/agents/skill/config.py` | L3 运行时健康度滑动窗口大小（默认 20） |
| `ENGRAM_SKILL_EVAL_SKIP_NO_SKILL` | true | `engram/backend/agents/skill/config.py` | L3 无激活 Skill 时是否跳过评估（默认 true） |
| `ENGRAM_SKILL_EVAL_TASK_JUDGE_ENABLED` | true | `engram/backend/agents/skill/config.py` | L3 任务质量四维评分开关（默认 true） |
| `ENGRAM_SKILL_EVAL_TASK_WEIGHTS` | 0.50,0.35,0.05,0.10 | `engram/backend/agents/skill/config.py` | L3 任务质量四维评分权重（默认 0.50,0.35,0.05,0.10） |
| `ENGRAM_SKILL_EVOLVE_COOLDOWN_TURNS` | 10 | `engram/backend/agents/skill/config.py` | L2 Skill 进化冷却轮数（默认 10） |
| `ENGRAM_SKILL_EVOLVE_ENABLED` | false | `engram/backend/agents/skill/config.py` | L2 Skill 自进化总开关（默认 false） |
| `ENGRAM_SKILL_EVOLVE_MAX_STEPS` | 5 | `engram/backend/agents/skill/config.py` | L2 Skill 单次进化最大迭代步数（默认 5） |
| `ENGRAM_SKILL_EVOLVE_MIN_SELECTIONS` | 5 | `engram/backend/agents/skill/config.py` | L2 Skill 触发进化最少命中次数（默认 5） |
| `ENGRAM_SKILL_EVOLVE_MUTATE_BUDGET` | 20 | `engram/backend/agents/skill/config.py` | L2 Skill 进化变异预算上限（默认 20） |
| `ENGRAM_SKILL_EVOLVE_THRESHOLD` | 0.3 | `engram/backend/agents/skill/config.py` | L2 Skill 触发进化 effective_rate 阈值（默认 0.3） |
| `ENGRAM_SKILL_HUB_AUDIT` | true | `engram/backend/agents/skill/config.py` | Skill Hub 安装审计日志开关（默认 true） |
| `ENGRAM_SKILL_HUB_ENABLED` | true | `engram/backend/agents/skill/config.py` | Skill Hub 远程源开关（默认 true） |
| `ENGRAM_SKILL_HUB_QUARANTINE` | true | `engram/backend/agents/skill/config.py` | Skill Hub 下载隔离沙箱检查开关（默认 true） |
| `ENGRAM_SKILL_INCLUDE_BUILTIN` | true | `engram/backend/agents/skill/config.py` | 是否加载 builtin skill |
| `ENGRAM_SKILL_MAX_INJECT` | 3 | `engram/backend/agents/skill/config.py` | 单轮最多注入 skill 数 |
| `ENGRAM_SKILL_MIN_SELECTIONS` | 5 | `engram/backend/agents/skill/config.py` | 淘汰判定最少命中数 |
| `ENGRAM_SKILL_QUALITY_THRESHOLD` | 0.3 | `engram/backend/agents/skill/config.py` | skill 质量淘汰阈值 |
| `FAKE_BASE_URL` | （空） | `engram/backend/agents/config/provider_profile.py` | fake API 端点 |
| `FAKE_ENABLED` | true | `engram/backend/agents/config/provider_config.py` | 单独禁用 fake（false=禁用） |
| `FAKE_MODEL` | fake-chat | `engram/backend/agents/config/provider_profile.py` | fake 默认模型 |
| `GEMINI_API_KEY` | — | `engram/backend/agents/config/provider_profile.py`<br>`engram/backend/agents/multiagent/credentials/pi_credential.py`<br>`engram/backend/agents/multiagent/redaction.py`<br>`engram/backend/agents/multiagent/runtimes/pi_runtime.py` | gemini API 密钥 |
| `GEMINI_BASE_URL` | https://generativelanguage.googleapis.com/v1beta | `engram/backend/agents/config/provider_profile.py` | gemini API 端点 |
| `GEMINI_ENABLED` | true | `engram/backend/agents/config/provider_config.py` | 单独禁用 gemini（false=禁用） |
| `GEMINI_MODEL` | gemini-2.0-flash | `engram/backend/agents/config/provider_profile.py` | gemini 默认模型 |
| `GITHUB_TOKEN` | — | `engram/backend/agents/skill/hub/sources/github_source.py` | GitHub Skill Hub API 访问令牌（可选，提升限额或访问私有仓库） |
| `GOOGLE_API_KEY` | — | `engram/backend/agents/multiagent/redaction.py` | Google Gemini API 密钥（Pi/脱敏识别用） |
| `GROQ_API_KEY` | — | `engram/backend/agents/multiagent/credentials/pi_credential.py`<br>`engram/backend/agents/multiagent/redaction.py`<br>`engram/backend/agents/multiagent/runtimes/pi_runtime.py` | Groq API 密钥（Pi specialist 可用） |
| `KIMI_API_KEY` | — | `engram/backend/agents/multiagent/credentials/pi_credential.py`<br>`engram/backend/agents/multiagent/redaction.py`<br>`engram/backend/agents/multiagent/runtimes/pi_runtime.py` | Kimi (Moonshot) API 密钥（Pi specialist 可用） |
| `LOCALAPPDATA` | （空） | `engram/backend/agents/sandbox/runtimes/local_runtime.py` | Windows 本地应用数据目录（用于探测 Git Bash 路径） |
| `MINIMAX_API_KEY` | — | `engram/backend/agents/multiagent/credentials/pi_credential.py`<br>`engram/backend/agents/multiagent/redaction.py`<br>`engram/backend/agents/multiagent/runtimes/pi_runtime.py` | MiniMax API 密钥（Pi specialist 可用） |
| `MISTRAL_API_KEY` | — | `engram/backend/agents/multiagent/credentials/pi_credential.py`<br>`engram/backend/agents/multiagent/redaction.py`<br>`engram/backend/agents/multiagent/runtimes/pi_runtime.py` | Mistral API 密钥（Pi specialist 可用） |
| `OPENAI_API_KEY` | — | `engram/backend/agents/config/provider_profile.py`<br>`engram/backend/agents/multiagent/credentials/pi_credential.py`<br>`engram/backend/agents/multiagent/redaction.py`<br>`engram/backend/agents/multiagent/runtimes/codex_runtime.py`<br>`engram/backend/agents/multiagent/runtimes/pi_runtime.py` | openai API 密钥 |
| `OPENAI_BASE_URL` | （空） | `engram/backend/agents/config/provider_profile.py` | openai API 端点 |
| `OPENAI_ENABLED` | true | `engram/backend/agents/config/provider_config.py` | 单独禁用 openai（false=禁用） |
| `OPENAI_MODEL` | gpt-4.1-mini | `engram/backend/agents/config/provider_profile.py` | openai 默认模型 |
| `OPENROUTER_API_KEY` | — | `engram/backend/agents/multiagent/credentials/pi_credential.py`<br>`engram/backend/agents/multiagent/redaction.py`<br>`engram/backend/agents/multiagent/runtimes/pi_runtime.py` | OpenRouter API 密钥（Pi specialist 可用） |
| `PI_CODING_AGENT_DIR` | — | `engram/backend/agents/multiagent/credentials/pi_credential.py`<br>`engram/backend/agents/multiagent/runtimes/pi_runtime.py` | Pi specialist 配置与凭证目录覆盖 |
| `QWEN_API_KEY` | — | `engram/backend/agents/config/provider_profile.py`<br>`engram/backend/agents/multiagent/credentials/pi_credential.py` | qwen API 密钥 |
| `QWEN_BASE_URL` | https://dashscope.aliyuncs.com/compatible-mode/v1 | `engram/backend/agents/config/provider_profile.py`<br>`engram/backend/agents/multiagent/credentials/pi_credential.py` | qwen API 端点 |
| `QWEN_ENABLED` | true | `engram/backend/agents/config/provider_config.py` | 单独禁用 qwen（false=禁用） |
| `QWEN_MODEL` | qwen-plus | `engram/backend/agents/config/provider_profile.py`<br>`engram/backend/agents/multiagent/credentials/pi_credential.py` | qwen 默认模型 |
| `TAVILY_API_KEY` | （空） | `engram/backend/agents/agent_tools/builtin/tavily_search.py`<br>`engram/backend/app/cli/doctor.py`<br>`engram/backend/app/cli/probes.py`<br>`engram/backend/app/tui/settings_screen.py` | Tavily 联网搜索密钥（留空回退 DuckDuckGo） |
| `TOGETHER_API_KEY` | — | `engram/backend/agents/multiagent/credentials/pi_credential.py`<br>`engram/backend/agents/multiagent/redaction.py`<br>`engram/backend/agents/multiagent/runtimes/pi_runtime.py` | Together AI API 密钥（Pi specialist 可用） |
| `XAI_API_KEY` | — | `engram/backend/agents/multiagent/credentials/pi_credential.py`<br>`engram/backend/agents/multiagent/redaction.py`<br>`engram/backend/agents/multiagent/runtimes/pi_runtime.py` | xAI (Grok) API 密钥（Pi specialist 可用） |
| `XIAOMI_API_KEY` | — | `engram/backend/agents/multiagent/credentials/pi_credential.py`<br>`engram/backend/agents/multiagent/redaction.py`<br>`engram/backend/agents/multiagent/runtimes/pi_runtime.py` | Xiaomi API 密钥（Pi specialist 可用） |
| `ZAI_API_KEY` | — | `engram/backend/agents/multiagent/credentials/pi_credential.py`<br>`engram/backend/agents/multiagent/redaction.py`<br>`engram/backend/agents/multiagent/runtimes/pi_runtime.py` | Z.ai API 密钥（Pi specialist 可用） |
| `ZHIPU_API_KEY` | — | `engram/backend/agents/config/provider_profile.py`<br>`engram/backend/agents/multiagent/credentials/pi_credential.py` | zhipu API 密钥 |
| `ZHIPU_BASE_URL` | https://open.bigmodel.cn/api/paas/v4 | `engram/backend/agents/config/provider_profile.py`<br>`engram/backend/agents/multiagent/credentials/pi_credential.py` | zhipu API 端点 |
| `ZHIPU_ENABLED` | true | `engram/backend/agents/config/provider_config.py` | 单独禁用 zhipu（false=禁用） |
| `ZHIPU_MODEL` | glm-4-plus | `engram/backend/agents/config/provider_profile.py`<br>`engram/backend/agents/multiagent/credentials/pi_credential.py` | zhipu 默认模型 |
