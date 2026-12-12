# Engram Dockerfile — 深度研究 Agent 容器镜像
#
# 构建: docker build -t engram .
# 运行: docker run -it --rm engram          (TUI 交互)
#        docker run --rm engram run "问题"   (单次研究)
#
# 镜像包含: Python 3.12 + 项目代码 + 全部依赖 + Node.js 24（MCP stdio + pi agent）
# 挂载卷: /app/.engram（运行时数据） /app/skills（用户 skill）

# ---- 单阶段构建：Python 3.12 + 项目代码 ----
FROM python:3.12-slim AS base

# 系统依赖：git（skill clone）+ curl + Node.js 24（MCP stdio server + pi coding agent）
RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    curl \
    ca-certificates \
    && curl -fsSL https://deb.nodesource.com/setup_24.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*

ARG NPM_REGISTRY=
RUN NODE_OPTIONS="--dns-result-order=ipv4first" sh -c '\
    npm install -g --ignore-scripts --no-audit --no-fund --loglevel=http --maxsockets=4 ${NPM_REGISTRY:+--registry="$NPM_REGISTRY"} --fetch-timeout=25000 @earendil-works/pi-coding-agent \
    || npm install -g --ignore-scripts --no-audit --no-fund --loglevel=http --maxsockets=4 --registry=https://registry.npmmirror.com @earendil-works/pi-coding-agent' \
    && which pi && pi --version

WORKDIR /app

# 先复制依赖描述（利用 Docker layer cache）
COPY pyproject.toml ./
COPY engram/ engram/

# 安装项目（editable + dev + docker 测试/沙箱工具）
# pyyaml 已在 pyproject.toml dependencies 中（memory store 需要）
# optional provider 包按需安装：pip install -e ".[anthropic,gemini,ollama]"
RUN pip install --no-cache-dir -e ".[dev,docker]"

# 运行时数据卷（.engram: DB/logs/artifacts/memory，skills: 用户 skill）
VOLUME ["/app/.engram", "/app/skills"]

# 默认环境变量（可被 -e 或 .env 覆盖）
# 容器内默认 Local sandbox（container 安全档位）；如需 Sidecar 隔离沙箱设 ENGRAM_SANDBOX_URL
ENV ENGRAM_DOCKER=1 \
    ENGRAM_SKILL_DB_PATH=/app/.engram/skills.db \
    ENGRAM_MCP_CONFIG_PATH=/app/.engram/mcp_servers.yaml \
    ENGRAM_MEMORY_STORAGE_PATH=/app/.engram/memory \
    ENGRAM_MEMORY_USE=default \
    ENGRAM_MEMORY_PHASE2_ENABLED=true \
    ENGRAM_MULTIAGENT_ENABLED=true \
    ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.local.local_sandbox_provider:LocalSandboxProvider \
    ENGRAM_SANDBOX_LOCAL_PROFILE=container \
    ENGRAM_SANDBOX_EXECUTOR=local \
    PYTHONUNBUFFERED=1

# 入口：engram 命令
ENTRYPOINT ["engram"]
CMD []
