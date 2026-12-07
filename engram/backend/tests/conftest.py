"""测试根 conftest — 全局隔离。

两件事：

1. 会话库隔离：网关会话持久化（E2E 缺陷 F 修复，默认 SQLite
   .engram/gateway.db）之后，任何 create_app 的测试若不隔离会互相看见
   对方创建的会话。autouse fixture 把会话库指向每测试独立的 tmp 路径。

2. .env 剥离：仓库根若存在真实 .env（演示/开发用，含 ENGRAM_REDIS_URL
   等），gateway.main 导入期的 load_dotenv 会把它灌进测试进程——记忆/
   沙箱/skill 测试随之走真连接或不同实现路径（顺序性红测试）。测试基线
   是"无 .env"的密封环境：每测试剥掉这些键（monkeypatch 自动还原）。
"""

from __future__ import annotations

import os

import pytest


def pytest_configure(config):
    # 防呆默认：个别收集期导入 main 的路径也不会碰真实 .engram/gateway.db
    os.environ.setdefault("ENGRAM_GATEWAY_DB", "memory")


# gateway.main 的 load_dotenv 会从仓库根 .env 注入的运行时键（测试密封基线=全部缺席）
_DOTENV_RUNTIME_KEYS = (
    "ENGRAM_REDIS_URL",
    "ENGRAM_MEMORY_PG_DSN",
    "ENGRAM_MEMORY_CONNECT_TIMEOUT",
    "ENGRAM_MEMORY_TTL_SECONDS",
    "ENGRAM_CHECKPOINT_DSN",
    "ENGRAM_PG_DSN",
    "ENGRAM_RUNS_PG_DSN",
    "ENGRAM_MEMORY_USE",
    "ENGRAM_MEMORY_PHASE2_ENABLED",
    "ENGRAM_SKILL_ENABLED",
    "ENGRAM_SANDBOX_USE",
    "ENGRAM_SANDBOX_ALLOW_HOST_BASH",
    "ENGRAM_MCP_ENABLED",
    "ENGRAM_MULTIAGENT_ENABLED",
    # review medium：本 change 自己引入/断言默认的开关也要剥（否则 dev .env
    # 存在时按序红测试）
    "ENGRAM_WEB_UI_ENABLED",
    "ENGRAM_WEB_UI_DIST",
    "ENGRAM_GATEWAY_DB",
    "ENGRAM_SKILL_EVOLVE_ENABLED",
    "ENGRAM_SKILL_EVAL_ENABLED",
    "ENGRAM_SKILL_DB_PATH",
    "ENGRAM_SKILL_DIRS",
    "ENGRAM_SKILL_INCLUDE_BUILTIN",
    "ENGRAM_MCP_CONFIG_PATH",
    "ENGRAM_MEMORY_STORAGE_PATH",
    "ENGRAM_GATEWAY_URL",
    "ENGRAM_GATEWAY_ADMIN_TOKEN",
    "ENGRAM_GATEWAY_AUTH_TOKEN",
    "ENGRAM_MULTIAGENT_L2_ENABLED",
    "ENGRAM_MULTIAGENT_L3_ENABLED",
    "ENGRAM_LOCALE",
)


@pytest.fixture(autouse=True)
def _hermetic_runtime_env(monkeypatch, tmp_path):
    """每测试：剥离 .env 注入的运行时键 + 独立 SQLite 会话库。"""
    for key in _DOTENV_RUNTIME_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr("engram.backend.app.i18n._current_locale", None)
    monkeypatch.setenv("ENGRAM_GATEWAY_DB", str(tmp_path / "gateway.db"))
    yield
