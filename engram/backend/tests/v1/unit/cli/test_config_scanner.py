"""配置扫描器测试 — 生成/反向校验/模板校验（change simplify-configuration）。"""
from __future__ import annotations

from engram.backend.app.cli import config_scanner as cs


def test_scan_finds_literal_and_provider_reads():
    vars_ = cs.scan(cs.project_root())
    # 字面量读取
    assert "ENGRAM_MCP_ENABLED" in vars_
    assert "ENGRAM_MEMORY_USE" in vars_
    assert "TAVILY_API_KEY" in vars_
    assert vars_["ENGRAM_MCP_ENABLED"].default_text() == "false"
    # provider profile 动态读取的补齐
    assert "DEEPSEEK_API_KEY" in vars_
    assert "DEEPSEEK_BASE_URL" in vars_
    assert "DEEPSEEK_ENABLED" in vars_
    # 变量都能追到至少一个读取模块
    assert all(v.modules for v in vars_.values())


def test_scan_resolves_helper_calls_and_env_constants():
    """辅助函数参数 / 常量表里的变量也要进文档（否则参考不完整）。"""
    vars_ = cs.scan(cs.project_root())
    # _env_bool("ENGRAM_MULTIAGENT_ENABLED", True)
    assert vars_["ENGRAM_MULTIAGENT_ENABLED"].default_text() == "True"
    # _ENV_KEYS = ("ENGRAM_CHECKPOINT_DSN", "ENGRAM_PG_DSN")
    assert "ENGRAM_PG_DSN" in vars_


def test_generated_docs_and_template_are_in_sync():
    problems = cs.validate(cs.project_root())
    assert problems == [], "\n".join(problems)


def test_fake_variable_in_docs_fails_validation():
    root = cs.project_root()
    docs = (root / cs._DOC_REL).read_text(encoding="utf-8")
    fake = docs + "\n| `ENGRAM_FAKE_VAR` | x | `fake.py` | fake |\n"
    problems = cs.validate(root, docs_text=fake)
    assert any("ENGRAM_FAKE_VAR" in p for p in problems)


def test_deleting_tavily_from_template_fails_validation():
    root = cs.project_root()
    template = (root / cs._TEMPLATE_REL).read_text(encoding="utf-8")
    without = "\n".join(
        line for line in template.splitlines() if "TAVILY_API_KEY" not in line
    )
    problems = cs.validate(root, template_text=without)
    assert any("TAVILY_API_KEY" in p for p in problems)


def test_env_example_is_minimal():
    """模板分块：未注释最小集（默认 provider 三字段+权力开关）+ 注释组。

    provider 组三字段成组（API_KEY/BASE_URL/MODEL）；进阶示例必须全部是
    代码真实读取点（--check 兜底），防止模板腐烂。
    """
    root = cs.project_root()
    text = (root / cs._TEMPLATE_REL).read_text(encoding="utf-8")
    keys = cs._template_keys(text)
    assert keys == {
        # 默认 provider 三字段（key 空、url 默认值、model 留空）
        "DEEPSEEK_API_KEY",
        "DEEPSEEK_BASE_URL",
        "DEEPSEEK_MODEL",
        "TAVILY_API_KEY",
        "ENGRAM_MCP_ENABLED",
        "ENGRAM_SANDBOX_USE",
        # 其他 provider 组（三字段成组，全部注释态）
        "OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL",
        "QWEN_API_KEY", "QWEN_BASE_URL", "QWEN_MODEL",
        "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL",
        "GEMINI_API_KEY", "GEMINI_BASE_URL", "GEMINI_MODEL",
        "ZHIPU_API_KEY", "ZHIPU_BASE_URL", "ZHIPU_MODEL",
        "CUSTOM_API_KEY", "CUSTOM_BASE_URL", "CUSTOM_MODEL",
        # 进阶示例（全部注释态）
        "ENGRAM_REDIS_URL",
        "ENGRAM_MEMORY_PG_DSN",
        "ENGRAM_CHECKPOINT_DSN",
        "ENGRAM_RUNS_PG_DSN",
        "ENGRAM_MEMORY_USE",
        "ENGRAM_MEMORY_PHASE2_ENABLED",
        "ENGRAM_SKILL_ENABLED",
        "ENGRAM_MULTIAGENT_ENABLED",
        "ENGRAM_MULTIAGENT_SPECIALISTS",
        "ENGRAM_MULTIAGENT_PI_PROVIDER",
        "ENGRAM_MULTIAGENT_PI_API_KEY",
        "ENGRAM_MULTIAGENT_PI_BASE_URL",
        "ENGRAM_MULTIAGENT_PI_MODEL",
        "ENGRAM_MULTIAGENT_PI_THINKING",
        "ENGRAM_MULTIAGENT_PI_AUTO_INSTALL",
        "ENGRAM_SANDBOX_ALLOW_HOST_BASH",
        "ENGRAM_GATEWAY_URL",
        "ENGRAM_GATEWAY_AUTH_TOKEN",
    }
    # 未注释键：默认 provider 三字段 + 权力授予开关（行为不变）
    active = {
        line.split("=", 1)[0].strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#") and "=" in line
    }
    assert active == {
        "DEEPSEEK_API_KEY",
        "DEEPSEEK_BASE_URL",
        "DEEPSEEK_MODEL",
        "ENGRAM_MCP_ENABLED",
        "ENGRAM_SANDBOX_USE",
    }


def test_render_is_deterministic():
    first = cs.render(cs.scan(cs.project_root()))
    second = cs.render(cs.scan(cs.project_root()))
    assert first == second
