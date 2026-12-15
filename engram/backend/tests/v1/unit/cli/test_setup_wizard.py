"""首次启动配置向导（setup_wizard）单元测试。"""
from __future__ import annotations

from pathlib import Path

from engram.backend.app.cli import setup_wizard


def _active_env_lines(content: str) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, val = stripped.split("=", 1)
        result.setdefault(key.strip(), []).append(val.strip())
    return result


def test_build_env_content_with_repo_template_emits_active_pg_dsn(tmp_path: Path) -> None:
    """使用仓库 .env.example（其中 ENGRAM_PG_DSN 为注释态）时必须生成激活的 ENGRAM_PG_DSN。"""
    repo_root = Path(__file__).resolve().parents[6]
    template = (repo_root / ".env.example").read_text(encoding="utf-8")
    (tmp_path / ".env.example").write_text(template, encoding="utf-8")

    content = setup_wizard._build_env_content(
        tmp_path,
        configs={"deepseek": {"api_key": "sk-wizard", "base_url": "", "model": ""}},
        skill=True,
        mcp=False,
        sandbox="",
    )
    active = _active_env_lines(content)
    assert active["DEEPSEEK_API_KEY"] == ["sk-wizard"]
    assert active["ENGRAM_PG_DSN"] == ["postgresql://engram:engram@localhost:5432/engram"]
    assert len(active["ENGRAM_GATEWAY_AUTH_TOKEN"]) == 1
    assert len(active["ENGRAM_GATEWAY_AUTH_TOKEN"][0]) >= 32
    assert active["ENGRAM_SKILL_ENABLED"] == ["true"]
    assert active["ENGRAM_MCP_ENABLED"] == ["false"]


def test_build_env_content_minimal_template_emits_active_pg_dsn_once(tmp_path: Path) -> None:
    """.env.example 不存在时回退 _MINIMAL_TEMPLATE，仍写入唯一激活的 ENGRAM_PG_DSN。"""
    content = setup_wizard._build_env_content(
        tmp_path,
        configs={"deepseek": {"api_key": "sk-min", "base_url": "", "model": ""}},
        skill=False,
        mcp=False,
        sandbox="",
    )
    active = _active_env_lines(content)
    assert active["DEEPSEEK_API_KEY"] == ["sk-min"]
    assert active["ENGRAM_PG_DSN"] == ["postgresql://engram:engram@localhost:5432/engram"]
    assert len(active["ENGRAM_GATEWAY_AUTH_TOKEN"]) == 1
    assert len(active["ENGRAM_GATEWAY_AUTH_TOKEN"][0]) >= 32


def test_build_env_content_accepts_explicit_gateway_auth_token(tmp_path: Path) -> None:
    content = setup_wizard._build_env_content(
        tmp_path,
        configs={"deepseek": {"api_key": "sk-tok", "base_url": "", "model": ""}},
        skill=False,
        mcp=False,
        sandbox="",
        gateway_auth_token="explicit-wizard-token",
    )
    active = _active_env_lines(content)
    assert active["ENGRAM_GATEWAY_AUTH_TOKEN"] == ["explicit-wizard-token"]


def test_minimal_template_contains_default_pg_dsn() -> None:
    """_MINIMAL_TEMPLATE 自身即包含未注释的默认 ENGRAM_PG_DSN 与 ENGRAM_GATEWAY_AUTH_TOKEN。"""
    active = _active_env_lines(setup_wizard._MINIMAL_TEMPLATE)
    assert active["ENGRAM_PG_DSN"] == ["postgresql://engram:engram@localhost:5432/engram"]
    assert "ENGRAM_GATEWAY_AUTH_TOKEN" in active


def test_ensure_config_interactive_writes_active_pg_dsn(tmp_path: Path, monkeypatch) -> None:
    """完整交互向导生成的 .env 包含激活的 ENGRAM_PG_DSN，首次启动不会触发缺 DSN fail-fast。"""
    for key in (
        "DEEPSEEK_API_KEY",
        "OPENAI_API_KEY",
        "QWEN_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "ZHIPU_API_KEY",
        "CUSTOM_API_KEY",
    ):
        monkeypatch.delenv(key, raising=False)

    answers = iter([
        "1",           # deepseek
        "sk-first-run",  # api key
        "",            # default model
        "n",           # no more providers
        "",            # skill default (False)
        "",            # mcp default (False)
        "",            # sandbox default (disabled)
    ])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))

    ok = setup_wizard.ensure_config(tmp_path)
    assert ok is True
    env_file = tmp_path / ".env"
    assert env_file.exists()
    active = _active_env_lines(env_file.read_text(encoding="utf-8"))
    assert active["DEEPSEEK_API_KEY"] == ["sk-first-run"]
    assert active["ENGRAM_PG_DSN"] == ["postgresql://engram:engram@localhost:5432/engram"]
    assert len(active["ENGRAM_GATEWAY_AUTH_TOKEN"]) == 1
    assert len(active["ENGRAM_GATEWAY_AUTH_TOKEN"][0]) >= 32
