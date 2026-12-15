"""`engram doctor` 测试 — 三态判定、broken 场景、JSON 输出。"""
from __future__ import annotations

import io
import json
from pathlib import Path

from rich.console import Console

from engram.backend.app.cli import doctor
from engram.backend.app.cli.init_cmd import DOCKER_SANDBOX, LOCAL_SANDBOX
from engram.backend.app.cli.probes import ProbeResult


def _probes(**overrides: bool) -> dict[str, ProbeResult]:
    defaults = {
        "docker": True, "pg": True, "redis": True, "node": True,
        "mcp_config": True, "llm": True, "tavily": True,
    }
    defaults.update(overrides)
    return {
        name: ProbeResult(name, ok, f"{name} {'ok' if ok else 'missing'}")
        for name, ok in defaults.items()
    }


def _set_all_enabled(monkeypatch) -> None:
    monkeypatch.setenv("ENGRAM_MEMORY_USE", "default")
    monkeypatch.setenv("ENGRAM_REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setenv("ENGRAM_PG_DSN", "postgresql://engram:engram@localhost:5432/engram")
    monkeypatch.setenv("ENGRAM_MEMORY_PHASE2_ENABLED", "true")
    monkeypatch.setenv("ENGRAM_SKILL_ENABLED", "true")
    monkeypatch.setenv("ENGRAM_MULTIAGENT_ENABLED", "true")
    monkeypatch.setenv("ENGRAM_MCP_ENABLED", "true")
    monkeypatch.setenv("ENGRAM_SANDBOX_USE", DOCKER_SANDBOX)
    monkeypatch.setenv("ENGRAM_GATEWAY_AUTH_TOKEN", "tok-doctor-test")
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-test")


def test_all_healthy_has_no_broken(monkeypatch, tmp_path: Path):
    _set_all_enabled(monkeypatch)
    report = doctor.build_report(tmp_path, probes=_probes())
    assert report.has_broken is False
    states = {cap.key: cap.state for cap in report.capabilities}
    assert states["llm"] == "on"
    assert states["gateway_auth"] == "on"
    assert states["mcp"] == "on"
    assert states["sandbox"] == "on"
    assert all(item.state in ("ok", "skipped") for item in report.connectivity)


def test_mcp_enabled_but_config_missing_is_broken(monkeypatch, tmp_path: Path):
    _set_all_enabled(monkeypatch)
    probes = _probes(mcp_config=False)
    probes["mcp_config"] = ProbeResult(
        "mcp_config", False, "缺少 MCP 配置文件（/tmp/.engram/mcp_servers.yaml）",
        "创建该文件或关闭 MCP",
    )
    report = doctor.build_report(tmp_path, probes=probes)
    mcp = next(c for c in report.capabilities if c.key == "mcp")
    assert mcp.state == "broken"
    assert "mcp_servers.yaml" in mcp.detail
    assert mcp.fix
    conn = next(c for c in report.connectivity if c.key == "mcp")
    assert conn.state == "fail"


def test_no_redis_marks_hot_tier_off_and_missing_pg_is_broken(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("ENGRAM_REDIS_URL", raising=False)
    monkeypatch.delenv("ENGRAM_PG_DSN", raising=False)
    monkeypatch.setenv("ENGRAM_MEMORY_USE", "default")
    report = doctor.build_report(tmp_path, probes=_probes(redis=False, pg=False))
    hot = next(c for c in report.capabilities if c.key == "memory_hot")
    pg = next(c for c in report.capabilities if c.key == "postgres")
    llm = next(c for c in report.capabilities if c.key == "llm")
    assert hot.state == "off" and "未配置" in hot.detail
    assert pg.state == "broken" and "ENGRAM_PG_DSN" in pg.detail
    assert llm.state == "on"
    assert report.has_broken is True


def test_phase2_without_memory_is_broken(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("ENGRAM_MEMORY_PHASE2_ENABLED", "true")
    monkeypatch.delenv("ENGRAM_MEMORY_USE", raising=False)
    report = doctor.build_report(tmp_path, probes=_probes())
    phase2 = next(c for c in report.capabilities if c.key == "memory_phase2")
    assert phase2.state == "broken"
    assert "ENGRAM_MEMORY_USE" in phase2.fix


def test_docker_sandbox_without_docker_is_broken(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("ENGRAM_SANDBOX_USE", DOCKER_SANDBOX)
    report = doctor.build_report(tmp_path, probes=_probes(docker=False))
    sandbox = next(c for c in report.capabilities if c.key == "sandbox")
    assert sandbox.state == "broken"
    assert sandbox.fix


def test_local_sandbox_reports_host_bash(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("ENGRAM_SANDBOX_USE", LOCAL_SANDBOX)
    monkeypatch.setenv("ENGRAM_SANDBOX_ALLOW_HOST_BASH", "true")
    report = doctor.build_report(tmp_path, probes=_probes())
    sandbox = next(c for c in report.capabilities if c.key == "sandbox")
    assert sandbox.state == "on"
    assert "宿主机 bash" in sandbox.detail


def test_run_doctor_json_and_exit_code(monkeypatch, tmp_path: Path, capsys):
    _set_all_enabled(monkeypatch)
    assert doctor.run_doctor(tmp_path, as_json=True, probes=_probes()) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["capabilities"] and payload["connectivity"]

    monkeypatch.setenv("ENGRAM_MCP_ENABLED", "true")
    assert doctor.run_doctor(
        tmp_path, as_json=True, probes=_probes(mcp_config=False),
    ) == 1


def test_doctor_tier_purpose_copy(monkeypatch, tmp_path: Path):
    """热层 off 文案精简为一句；核心 Postgres 缺失时明确指向 ENGRAM_PG_DSN。"""
    monkeypatch.delenv("ENGRAM_REDIS_URL", raising=False)
    monkeypatch.delenv("ENGRAM_PG_DSN", raising=False)
    monkeypatch.setenv("ENGRAM_MEMORY_USE", "default")
    report = doctor.build_report(tmp_path, probes=_probes(redis=False, pg=False))
    hot = next(c for c in report.capabilities if c.key == "memory_hot")
    pg = next(c for c in report.capabilities if c.key == "postgres")
    assert "ENGRAM_REDIS_URL" in hot.detail
    assert "功能不受影响" in hot.detail
    assert "ENGRAM_PG_DSN" in pg.detail
    assert pg.state == "broken"
    assert "；" not in hot.detail


def test_tui_capability_lines_show_deployment(monkeypatch, tmp_path: Path):
    """1.2：Inspector 运行环境行两态。"""
    from engram.backend.app.tui.cockpit import capability_lines

    class _Rep:
        deployment = "docker"
        capabilities = ()
    rendered = chr(10).join(str(line) for line in capability_lines(_Rep()))
    assert "运行环境：docker 容器" in rendered

    class _Rep2:
        deployment = "venv"
        capabilities = ()
    rendered = chr(10).join(str(line) for line in capability_lines(_Rep2()))
    assert "运行环境：宿主机直跑" in rendered


def test_tui_capability_lines_consume_same_report(monkeypatch, tmp_path: Path):
    """4.3：TUI Inspector 与 CLI 消费同一份 DoctorReport，状态一致。"""
    from engram.backend.app.tui.cockpit import capability_lines

    monkeypatch.setenv("ENGRAM_MCP_ENABLED", "true")
    report = doctor.build_report(tmp_path, probes=_probes(mcp_config=False))
    rendered = "\n".join(str(line) for line in capability_lines(report))
    for cap in report.capabilities:
        assert f"{cap.label}: {cap.state}" in rendered


def test_render_report_works(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("ENGRAM_MCP_ENABLED", "true")
    report = doctor.build_report(tmp_path, probes=_probes(mcp_config=False))
    console = Console(file=io.StringIO(), force_terminal=False, width=120)
    doctor.render_report(report, console)
    output = console.file.getvalue()
    assert "能力矩阵" in output
    assert "连通性检查" in output
    assert "broken" in output


def test_doctor_multiagent_reports_specialists_and_concurrency(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("ENGRAM_MULTIAGENT_ENABLED", "true")
    monkeypatch.setenv("ENGRAM_MULTIAGENT_SPECIALISTS", "subagent,pi")
    monkeypatch.setenv("ENGRAM_MULTIAGENT_MAX_CONCURRENT", "5")
    report = doctor.build_report(tmp_path, probes=_probes())
    ma = next(c for c in report.capabilities if c.key == "multiagent")
    assert ma.state == "on"
    assert "specialists=subagent,pi" in ma.detail
    assert "max_concurrent=5" in ma.detail

    monkeypatch.setenv("ENGRAM_MULTIAGENT_ENABLED", "false")
    report_off = doctor.build_report(tmp_path, probes=_probes())
    ma_off = next(c for c in report_off.capabilities if c.key == "multiagent")
    assert ma_off.state == "off"


def test_docker_sandbox_in_container_without_cli_auto_falls_back(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("ENGRAM_DOCKER", "1")
    monkeypatch.setenv("ENGRAM_SANDBOX_USE", DOCKER_SANDBOX)
    monkeypatch.delenv("ENGRAM_SANDBOX_URL", raising=False)
    monkeypatch.setattr("shutil.which", lambda _cmd: None)

    report = doctor.build_report(tmp_path, probes=_probes(docker=False))
    sandbox = next(c for c in report.capabilities if c.key == "sandbox")
    docker_conn = next(c for c in report.connectivity if c.key == "docker")
    assert sandbox.state == "on"
    assert "LocalSandboxProvider" in sandbox.detail
    assert docker_conn.state == "skipped"


def test_gateway_auth_token_on_never_leaks_and_missing_is_broken(monkeypatch, tmp_path: Path):
    secret = "tok-super-secret-value-12345"
    monkeypatch.setenv("ENGRAM_GATEWAY_AUTH_TOKEN", secret)
    report_on = doctor.build_report(tmp_path, probes=_probes())
    auth_on = next(c for c in report_on.capabilities if c.key == "gateway_auth")
    assert auth_on.state == "on"
    assert auth_on.detail == "已配置"
    assert secret not in json.dumps(report_on.to_dict(), ensure_ascii=False)

    monkeypatch.delenv("ENGRAM_GATEWAY_AUTH_TOKEN", raising=False)
    report_broken = doctor.build_report(tmp_path, probes=_probes())
    auth_broken = next(c for c in report_broken.capabilities if c.key == "gateway_auth")
    assert auth_broken.state == "broken"
    assert "engram init --force" in auth_broken.fix
    assert "ENGRAM_GATEWAY_AUTH_TOKEN" in auth_broken.fix
    assert report_broken.has_broken is True


def test_postgres_broken_fix_points_to_full_compose_stack(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("ENGRAM_PG_DSN", "postgresql://engram:engram@localhost:5432/engram")
    probes = _probes(pg=False)
    probes["pg"] = ProbeResult("pg", False, "Postgres 不可达", "")
    report = doctor.build_report(tmp_path, probes=probes)
    pg = next(c for c in report.capabilities if c.key == "postgres")
    assert pg.state == "broken"
    assert "docker compose up -d" in pg.fix
    assert "docker compose up -d postgres" not in pg.fix
