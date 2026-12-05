"""E9 /skill evolve|capture|history 命令 + config + SkillManager evolution_manager 单测。"""
from __future__ import annotations

from io import StringIO

from rich.console import Console

from engram.backend.app.cli.commands import CommandContext, _cmd_skill, handle_command
from engram.backend.agents.skill.config import SkillConfig, load_skill_config
from engram.backend.agents.skill.evolution.types import EvolutionRecord


# ── config ──────────────────────────────────────────────


def test_skill_config_evolve_defaults():
    cfg = SkillConfig()
    assert cfg.evolve_enabled is False
    assert cfg.evolve_threshold == 0.3
    assert cfg.evolve_min_selections == 5
    assert cfg.evolve_cooldown_turns == 10
    assert cfg.evolve_mutate_budget == 20
    assert cfg.evolve_max_steps == 5


def test_load_skill_config_evolve_env(monkeypatch):
    monkeypatch.setenv("ENGRAM_SKILL_EVOLVE_ENABLED", "true")
    monkeypatch.setenv("ENGRAM_SKILL_EVOLVE_THRESHOLD", "0.4")
    monkeypatch.setenv("ENGRAM_SKILL_EVOLVE_MAX_STEPS", "8")
    cfg = load_skill_config()
    assert cfg.evolve_enabled is True
    assert cfg.evolve_threshold == 0.4
    assert cfg.evolve_max_steps == 8


def test_load_skill_config_evolve_invalid_uses_default(monkeypatch):
    monkeypatch.setenv("ENGRAM_SKILL_EVOLVE_THRESHOLD", "abc")
    monkeypatch.setenv("ENGRAM_SKILL_EVOLVE_MAX_STEPS", "xyz")
    cfg = load_skill_config()
    assert cfg.evolve_threshold == 0.3
    assert cfg.evolve_max_steps == 5


# ── SkillManager evolution_manager ──────────────────────


def test_skill_manager_evolution_field_default_none():
    from engram.backend.agents.skill import SkillManager
    mgr = SkillManager(SkillConfig())
    assert mgr.get_evolution_manager() is None


def test_skill_manager_set_evolution():
    from engram.backend.agents.skill import SkillManager
    mgr = SkillManager(SkillConfig())
    sentinel = object()
    mgr.set_evolution_manager(sentinel)
    assert mgr.get_evolution_manager() is sentinel


# ── /skill 命令 ─────────────────────────────────────────


class _FakeEvolutionManager:
    def __init__(self, record=None, raises=None, cycle_records=None):
        self._record = record
        self._raises = raises
        self._cycle_records = cycle_records if cycle_records is not None else []
        self.cycle_called = 0
        self.captured_calls: list[tuple[str, str]] = []

    def run_cycle(self):
        self.cycle_called += 1
        return list(self._cycle_records)

    def evolve_skill(self, name):
        if self._raises:
            raise self._raises
        return self._record or EvolutionRecord(
            evolution_id="e1", skill_name=name, evolution_type="FIX", trigger="METRIC",
            baseline_id=f"{name}__imp", candidate_id=f"{name}__cand",
            failure_focus="f", mutation_diff="d", eval_score=0.8,
            gate_decision="accept", created_version_id=f"{name}__cand",
        )

    def capture_skill(self, pattern, suggested_name):
        if self._raises:
            raise self._raises
        self.captured_calls.append((pattern, suggested_name))
        name = suggested_name or "auto-derived"
        return self._record or EvolutionRecord(
            evolution_id="e2", skill_name=name, evolution_type="CAPTURED",
            trigger="CAPTURE", baseline_id=None, candidate_id=f"{name}__cand",
            failure_focus=pattern, mutation_diff="d", eval_score=0.75,
            gate_decision="accept", created_version_id=f"{name}__cand",
        )


class _FakeStore:
    def __init__(self, history=None):
        self._history = history or []

    def get_evolution_history(self, name, limit=20):
        return list(self._history)


class _FakeSkillManager:
    def __init__(self, evo=None, store=None):
        self._evo = evo
        self.store = store or _FakeStore()

    def get_evolution_manager(self):
        return self._evo


def _ctx(state, arg, runtime=None) -> CommandContext:
    return CommandContext(
        console=Console(file=StringIO(), force_terminal=False),
        renderer=None, state=state, runtime=runtime, arg=arg,
    )


def _runtime_with_evo(evo=None, store=None):
    mgr = _FakeSkillManager(evo=evo, store=store)
    return type("R", (), {"skill_manager": mgr})()


def _runtime_no_evo():
    mgr = _FakeSkillManager(evo=None)
    return type("R", (), {"skill_manager": mgr})()


# /skill evolve


def test_skill_evolve_success():
    rt = _runtime_with_evo(_FakeEvolutionManager())
    _cmd_skill(_ctx({}, "evolve sv", runtime=rt))  # 不抛


def test_skill_evolve_no_evo_manager():
    rt = _runtime_no_evo()
    _cmd_skill(_ctx({}, "evolve sv", runtime=rt))  # 提示 not enabled


def test_skill_evolve_not_found():
    rt = _runtime_with_evo(_FakeEvolutionManager(raises=ValueError("skill not found: sv")))
    _cmd_skill(_ctx({}, "evolve sv", runtime=rt))  # 提示 not found


def test_skill_evolve_no_arg_runs_cycle():
    evo = _FakeEvolutionManager()
    rt = _runtime_with_evo(evo)
    _cmd_skill(_ctx({}, "evolve", runtime=rt))
    assert evo.cycle_called == 1


# /skill evolve new


def test_skill_evolve_new_with_name_and_pattern():
    evo = _FakeEvolutionManager()
    rt = _runtime_with_evo(evo)
    _cmd_skill(_ctx({}, "evolve new new-skill 信源核验流程", runtime=rt))
    assert evo.captured_calls == [("信源核验流程", "new-skill")]


def test_skill_evolve_new_pattern_only():
    evo = _FakeEvolutionManager()
    rt = _runtime_with_evo(evo)
    _cmd_skill(_ctx({}, "evolve new 总结提PR前跑测试的流程", runtime=rt))
    assert evo.captured_calls == [("总结提PR前跑测试的流程", "")]


def test_skill_evolve_new_no_evo_manager():
    rt = _runtime_no_evo()
    _cmd_skill(_ctx({}, "evolve new pattern", runtime=rt))  # 提示 not enabled


def test_skill_evolve_new_empty_usage():
    rt = _runtime_with_evo(_FakeEvolutionManager())
    _cmd_skill(_ctx({}, "evolve new", runtime=rt))  # usage


# handle_command 分发


def test_handle_command_dispatches_evolve():
    rt = _runtime_with_evo(_FakeEvolutionManager())
    console = Console(file=StringIO(), force_terminal=False)
    handle_command("/skill evolve sv", console, None, {}, rt)  # 不抛


def test_handle_command_dispatches_evolve_new():
    evo = _FakeEvolutionManager()
    rt = _runtime_with_evo(evo)
    console = Console(file=StringIO(), force_terminal=False)
    handle_command("/skill evolve new new-skill pattern", console, None, {}, rt)
    assert evo.captured_calls == [("pattern", "new-skill")]


def test_manual_skill_evolve_lazy_builds_when_evolve_flag_disabled(tmp_path):
    """ENGRAM_SKILL_ENABLED=true 且 evolve_enabled=False 时，手动 /skill evolve 按需构建可用。"""
    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    from engram.backend.agents.skill import SkillManager

    (tmp_path / "skills").mkdir()
    cfg = SkillConfig(
        enabled=True,
        db_path=str(tmp_path / "skills.db"),
        skill_dirs=(str(tmp_path / "skills"),),
        include_builtin=False,
        evolve_enabled=False,
    )
    mgr = SkillManager(cfg)
    assert mgr.get_evolution_manager() is None

    fake_reg = type("Reg", (), {"get_model": lambda self, name: FakeListChatModel(responses=["ok"])})()
    rt = type("R", (), {"skill_manager": mgr, "capability_registry": fake_reg, "thread_journal": None})()
    buf = StringIO()
    console = Console(file=buf, force_terminal=False)
    handle_command("/skill evolve", console, None, {}, rt)

    out = buf.getvalue()
    assert "not enabled" not in out.lower()
    assert "Evolution cycle finished" in out
    assert mgr.get_evolution_manager() is not None


def test_manual_skill_evolve_reports_missing_model_and_disabled_module(tmp_path):
    from engram.backend.agents.skill import SkillManager

    (tmp_path / "skills").mkdir()
    mgr = SkillManager(SkillConfig(
        enabled=True, db_path=str(tmp_path / "skills.db"),
        skill_dirs=(str(tmp_path / "skills"),), include_builtin=False, evolve_enabled=False,
    ))
    rt_no_model = type("R", (), {"skill_manager": mgr, "capability_registry": None, "thread_journal": None})()
    buf1 = StringIO()
    handle_command("/skill evolve", Console(file=buf1, force_terminal=False), None, {}, rt_no_model)
    assert "researcher model not configured" in buf1.getvalue()

    rt_no_mgr = type("R", (), {"skill_manager": None})()
    buf2 = StringIO()
    handle_command("/skill evolve", Console(file=buf2, force_terminal=False), None, {}, rt_no_mgr)
    assert "Skill module not enabled" in buf2.getvalue()
