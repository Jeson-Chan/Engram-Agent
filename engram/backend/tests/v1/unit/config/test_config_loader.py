import pytest

from engram.backend.agents.config.loader import ConfigError, load_config


def test_loads_default_profile() -> None:
    config = load_config()

    assert config.runtime.expert_mode is False
    assert config.runtime.plan_enabled is True
    assert config.reporting.save_artifact is True
    assert config.runtime.logs_root == ".engram/logs"
    assert config.models.researcher_model == "fake-researcher"


def test_expert_mode_true_activates_profile() -> None:
    config = load_config(expert_mode=True)

    assert config.runtime.expert_mode is True
    assert config.runtime.reflection_enabled is True
    # EXPERT_PROFILE 替代了旧 fast/general/expert yaml profile（mode 枚举废弃），
    # 叠加层 max_loop_steps=100
    assert config.runtime.max_loop_steps == 100


def test_cli_override_can_change_expert_mode() -> None:
    config = load_config(expert_mode=True, cli_overrides={"expert_mode": False})

    assert config.runtime.expert_mode is False
    assert config.runtime.reflection_enabled is False


def test_missing_required_model_returns_clear_error() -> None:
    with pytest.raises(ConfigError, match="researcher_model is required"):
        load_config(cli_overrides={"researcher_model": ""})


def test_rejects_non_boolean_expert_mode() -> None:
    with pytest.raises(ConfigError, match="expert_mode must be a boolean"):
        load_config(cli_overrides={"expert_mode": "yes"})


def test_container_docker_sandbox_without_cli_falls_back_to_local(monkeypatch) -> None:
    monkeypatch.setenv("ENGRAM_DOCKER", "1")
    monkeypatch.setenv(
        "ENGRAM_SANDBOX_USE",
        "engram.backend.agents.sandbox.docker.docker_sandbox_provider:DockerSandboxProvider",
    )
    monkeypatch.delenv("ENGRAM_SANDBOX_URL", raising=False)
    monkeypatch.setattr("shutil.which", lambda _cmd: None)

    config = load_config()
    assert config.sandbox.use == (
        "engram.backend.agents.sandbox.local.local_sandbox_provider:LocalSandboxProvider"
    )
    assert config.sandbox.local_profile == "container"


def test_container_docker_sandbox_with_sidecar_url_keeps_docker(monkeypatch) -> None:
    docker_use = (
        "engram.backend.agents.sandbox.docker.docker_sandbox_provider:DockerSandboxProvider"
    )
    monkeypatch.setenv("ENGRAM_DOCKER", "1")
    monkeypatch.setenv("ENGRAM_SANDBOX_USE", docker_use)
    monkeypatch.setenv("ENGRAM_SANDBOX_URL", "http://sandbox:8080")
    monkeypatch.setattr("shutil.which", lambda _cmd: None)

    config = load_config()
    assert config.sandbox.use == docker_use
    assert config.sandbox.sandbox_url == "http://sandbox:8080"
