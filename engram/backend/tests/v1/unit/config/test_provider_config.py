import pytest

from engram.backend.agents.config.provider_config import (
    ProviderConfig,
    ProviderConfigError,
    discover_available_providers,
    get_provider_config,
    select_provider_config,
)


def test_selects_explicit_provider_before_default() -> None:
    config = select_provider_config(provider="openai")

    assert config.provider == "openai"
    assert config.model == "gpt-4.1-mini"


def test_selects_default_provider_when_not_explicit() -> None:
    config = select_provider_config(provider=None)

    assert config.provider == "deepseek"
    assert config.default is True


def test_model_override_keeps_provider_settings() -> None:
    config = select_provider_config(provider="qwen", model="qwen-max")

    assert config.provider == "qwen"
    assert config.model == "qwen-max"
    assert config.base_url == "https://dashscope.aliyuncs.com/compatible-mode/v1"


def test_missing_api_key_is_clear() -> None:
    config = ProviderConfig(
        provider="deepseek",
        model="deepseek-chat",
        api_key="",
        base_url=None,
        priority=10,
        default=True,
        enabled=True,
    )

    with pytest.raises(ProviderConfigError, match="api_key is empty for provider: deepseek"):
        config.require_api_key()


# ---- custom provider（三字段全必填，trim-providers-custom-endpoint）----

def test_custom_with_all_three_keys_is_available(monkeypatch) -> None:
    monkeypatch.setenv("CUSTOM_API_KEY", "sk-custom")
    monkeypatch.setenv("CUSTOM_BASE_URL", "https://relay.example.com/v1")
    monkeypatch.setenv("CUSTOM_MODEL", "some-model")

    available = discover_available_providers()
    custom = [c for c in available if c.provider == "custom"]
    assert custom, "custom 三键齐备应进入可用链"
    assert custom[0].base_url == "https://relay.example.com/v1"
    assert custom[0].model == "some-model"


def test_custom_missing_base_url_excluded_from_chain(monkeypatch) -> None:
    monkeypatch.setenv("CUSTOM_API_KEY", "sk-custom")
    monkeypatch.delenv("CUSTOM_BASE_URL", raising=False)
    monkeypatch.delenv("CUSTOM_MODEL", raising=False)

    available = discover_available_providers()
    assert all(c.provider != "custom" for c in available), "缺 BASE_URL/MODEL 的 custom 不得进可用链"


def test_custom_missing_keys_names_all_missing_vars(monkeypatch) -> None:
    monkeypatch.setenv("CUSTOM_API_KEY", "sk-custom")
    monkeypatch.delenv("CUSTOM_BASE_URL", raising=False)
    monkeypatch.delenv("CUSTOM_MODEL", raising=False)

    from engram.backend.agents.config.provider_config import _custom_missing_keys
    from engram.backend.agents.config.provider_config import _resolve_profile
    from engram.backend.agents.config.provider_profile import get_provider_profile

    config = _resolve_profile(get_provider_profile("custom"))
    missing = _custom_missing_keys("custom", config)
    assert missing == ["CUSTOM_BASE_URL", "CUSTOM_MODEL"]


def test_registry_contains_expected_providers_only() -> None:
    from engram.backend.agents.config.provider_profile import PROVIDER_PROFILES

    names = {p.name for p in PROVIDER_PROFILES}
    assert names == {
        "deepseek", "openai", "qwen", "anthropic", "gemini",
        "zhipu", "custom", "fake",
    }
