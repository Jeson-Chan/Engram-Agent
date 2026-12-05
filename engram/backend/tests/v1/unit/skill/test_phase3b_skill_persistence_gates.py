"""Phase 3B 阻断性持久闭环门禁测试 — SQLiteSkillStore 迁移备份、演化重启保留、在线退化回滚与串行队列容错。"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from pathlib import Path

import pytest

from engram.backend.agents.skill import SkillConfig, SkillManager
from engram.backend.agents.skill.config import SkillEvalConfig
from engram.backend.agents.skill.eval import EvalLayer
from engram.backend.agents.skill.evolution.focus.ive_focuser import IVEFocuser
from engram.backend.agents.skill.evolution.gates.git_ratchet import GitRatchet
from engram.backend.agents.skill.evolution.gates.score_delta_gate import ScoreDeltaGate
from engram.backend.agents.skill.evolution.manager import EvolutionManager
from engram.backend.agents.skill.evolution.mutators.llm_mutator import LLMMutator
from engram.backend.agents.skill.evolution.types import EvalResult, EvolutionContext
from engram.backend.agents.skill.store import SKILL_SCHEMA_VERSION, SQLiteSkillStore
from engram.backend.agents.skill.types import SkillLineage, SkillRecord
from engram.backend.agents.skill.worker import SkillPostRunTask, SkillPostRunWorker

# ── 1. SQLiteSkillStore PRAGMA + 迁移前 .bak 备份保护 ────────────────────


def test_sqlite_skill_store_pragmas_and_no_spurious_backup_on_fresh_db(tmp_path: Path) -> None:
    """全新 skills.db 启用 busy_timeout=5000、journal_mode=DELETE 与最新 user_version，且不产空备份。"""
    db_path = tmp_path / "skills.db"
    store = SQLiteSkillStore(db_path)
    try:
        timeout = store._conn.execute("PRAGMA busy_timeout").fetchone()[0]
        journal_mode = store._conn.execute("PRAGMA journal_mode").fetchone()[0]
        version = store._conn.execute("PRAGMA user_version").fetchone()[0]
        assert timeout == 5000
        assert journal_mode.lower() == "delete"
        assert version == SKILL_SCHEMA_VERSION
        assert not (tmp_path / "skills.db.bak").exists()
        assert not (tmp_path / "skills.db.v0.bak").exists()
    finally:
        store.close()


def test_sqlite_skill_store_legacy_migration_creates_bak_and_preserves_records(
    tmp_path: Path,
) -> None:
    """旧版（user_version=1）物理 skills.db 升级前自动生成 .v1.bak 与 .bak，且既有记录无损保留。"""
    db_path = tmp_path / "skills.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA user_version = 1")
    conn.execute(
        """
        CREATE TABLE skill_records (
            skill_id            TEXT PRIMARY KEY,
            name                TEXT NOT NULL,
            path                TEXT NOT NULL,
            content_hash        TEXT NOT NULL,
            is_active           INTEGER NOT NULL DEFAULT 1,
            generation          INTEGER NOT NULL DEFAULT 0,
            origin              TEXT NOT NULL DEFAULT 'IMPORTED',
            created_by          TEXT,
            description         TEXT NOT NULL DEFAULT '',
            allowed_tools       TEXT NOT NULL DEFAULT '[]',
            enabled             INTEGER NOT NULL DEFAULT 1,
            total_selections    INTEGER NOT NULL DEFAULT 0,
            total_applied       INTEGER NOT NULL DEFAULT 0,
            total_completions   INTEGER NOT NULL DEFAULT 0,
            total_fallbacks     INTEGER NOT NULL DEFAULT 0,
            created_at          TEXT NOT NULL,
            last_updated        TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        INSERT INTO skill_records (
            skill_id, name, path, content_hash, is_active, generation, origin,
            description, allowed_tools, enabled, total_selections, total_applied,
            total_completions, total_fallbacks, created_at, last_updated
        ) VALUES (
            'legacy__v0', 'legacy-skill', '/skills/legacy/SKILL.md', 'hash0',
            1, 0, 'IMPORTED', 'legacy desc', '["web_search"]', 1,
            8, 6, 5, 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'
        )
        """
    )
    conn.commit()
    conn.close()

    store = SQLiteSkillStore(db_path)
    try:
        # 迁移前自动备份 .v1.bak 与 .bak
        v1_bak = tmp_path / "skills.db.v1.bak"
        latest_bak = tmp_path / "skills.db.bak"
        assert v1_bak.is_file() and v1_bak.stat().st_size > 0
        assert latest_bak.is_file() and latest_bak.stat().st_size > 0

        # 验证备份文件确实是升级前的 v1 快照
        bak_conn = sqlite3.connect(str(v1_bak))
        try:
            assert bak_conn.execute("PRAGMA user_version").fetchone()[0] == 1
            bak_tables = {
                r[0]
                for r in bak_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            assert "skill_records" in bak_tables
            assert "skill_evolutions" not in bak_tables
        finally:
            bak_conn.close()

        # 升级后 PRAGMA 与新表齐全
        assert store._conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert store._conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
        assert store._conn.execute("PRAGMA user_version").fetchone()[0] == SKILL_SCHEMA_VERSION
        tables = {
            r[0]
            for r in store._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert {"skill_records", "skill_evolutions", "skill_eval_judgments", "task_quality_scores", "skill_eval_runs"} <= tables

        # 既有记录无损保留
        rec = store.get("legacy__v0")
        assert rec is not None
        assert rec.name == "legacy-skill"
        assert rec.total_selections == 8
        assert rec.total_completions == 5
        assert rec.allowed_tools == ("web_search",)
    finally:
        store.close()


# ── 2. 演化版本重启保留 + 在线退化回滚（GitRatchet） ──────────────────────


class _FakeEvolveLLM:
    def invoke(self, messages):
        prompt = messages[0].content if messages else ""
        if "只返 yes 或 no" in prompt:
            return type("R", (), {"content": "yes"})()
        if "编辑后的 body" in prompt:
            return type("R", (), {
                "content": (
                    "# Demo Skill\n\n"
                    "## 何时使用\n当需要结构化核验代码安全与持久层约束时使用。\n\n"
                    "## 步骤\n1. 先读取规格与边界约束。\n"
                    "2. 检查并发互斥锁与凭据脱敏路径。\n"
                    "3. 运行阻断性回归测试确认零失败。\n"
                )
            })()
        return type("R", (), {"content": "明确补充并发与脱敏步骤"})()


class _FakeJournal:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def append(self, event_type: str, payload: dict | None = None) -> None:
        self.events.append((event_type, payload or {}))


def test_evolved_version_survives_restart_and_rolls_back_on_online_degradation(
    tmp_path: Path,
) -> None:
    """演化晋升后的版本跨重启保留；上线后指标退化时由 GitRatchet 自动回滚且重启后保持回滚结果。"""
    skills_dir = tmp_path / "skills"
    demo_dir = skills_dir / "demo-skill"
    demo_dir.mkdir(parents=True)
    (demo_dir / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: demo security skill\n---\n"
        "# Demo Skill\n\n## 步骤\n1. 初步检查。\n",
        encoding="utf-8",
    )
    db_path = tmp_path / "skills.db"
    cfg = SkillConfig(
        enabled=True,
        db_path=str(db_path),
        skill_dirs=(str(skills_dir),),
        include_builtin=False,
        evolve_enabled=True,
        evolve_threshold=0.3,
        evolve_min_selections=5,
        evolve_cooldown_turns=10,
    )

    # Phase A: 启动、执行手动演化并晋升为 v1
    mgr1 = SkillManager(cfg)
    mgr1.load_startup(llm=None)
    v0 = mgr1.store.get_active("demo-skill")
    assert v0 is not None
    assert v0.lineage.generation == 0

    journal = _FakeJournal()
    evo1 = mgr1.build_evolution_manager(
        llm=_FakeEvolveLLM(), journal=journal, project_root=tmp_path
    )
    evo_rec = evo1.evolve_skill("demo-skill")
    assert evo_rec.gate_decision in ("accept", "accept_new_best")
    assert evo_rec.created_version_id is not None

    v1 = mgr1.store.get_active("demo-skill")
    assert v1 is not None
    assert v1.skill_id == evo_rec.created_version_id
    assert v1.lineage.generation == 1
    assert Path(v1.path).is_file()
    # 冷却锚点已在 manual evolve 后落盘
    cooldown_file = db_path.with_suffix(".cooldown.json")
    assert cooldown_file.is_file()
    cooldown_data = json.loads(cooldown_file.read_text(encoding="utf-8"))
    assert "demo-skill" in cooldown_data
    mgr1.store.close()

    # Phase B: 模拟重启 — 重新构造 SkillManager 并 load_startup()
    mgr2 = SkillManager(cfg)
    mgr2.load_startup(llm=None)
    active_after_restart = mgr2.store.get_active("demo-skill")
    assert active_after_restart is not None
    assert active_after_restart.skill_id == v1.skill_id
    assert mgr2.store.get(v0.skill_id).is_active is False
    assert len(mgr2.store.get_evolution_history("demo-skill")) == 1

    # Phase C: 模拟 v1 上线后指标严重退化（6 次选择，仅 1 次完成 -> effective_rate=0.167 < 0.3）
    for i in range(6):
        mgr2.store.record_selection(v1.skill_id)
        mgr2.store.record_outcome(
            v1.skill_id,
            run_id=f"degraded-run-{i}",
            applied=True,
            task_completed=(i == 0),
        )

    rollback_journal = _FakeJournal()
    evo2 = mgr2.build_evolution_manager(
        llm=_FakeEvolveLLM(), journal=rollback_journal, project_root=tmp_path
    )
    evo2.run_cycle()

    # GitRatchet 自动回滚回 v0，保留 v1 历史不删除，并记录 skill.rollback
    active_after_rollback = mgr2.store.get_active("demo-skill")
    assert active_after_rollback is not None
    assert active_after_rollback.skill_id == v0.skill_id
    versions = mgr2.store.get_versions("demo-skill")
    assert {v.skill_id for v in versions} == {v0.skill_id, v1.skill_id}
    assert any(
        ev_type == "skill.rollback" and payload.get("to_skill_id") == v0.skill_id
        for ev_type, payload in rollback_journal.events
    )
    mgr2.store.close()

    # Phase D: 再次重启后回滚结果依然持久保留
    mgr3 = SkillManager(cfg)
    mgr3.load_startup(llm=None)
    assert mgr3.store.get_active("demo-skill").skill_id == v0.skill_id
    mgr3.store.close()


# ── 3. EvolutionManager 异常隔离与 staging 清理 ──────────────────────────


def test_evolution_manager_isolates_trigger_and_eval_errors_and_cleans_staging(
    tmp_path: Path,
) -> None:
    """单个 trigger 或 candidate 评估抛异常时：隔离错误、清理 staging，不影响其余 skill 演化。"""
    store = SQLiteSkillStore(tmp_path / "skills.db")
    try:
        s1_md = tmp_path / "s1" / "SKILL.md"
        s2_md = tmp_path / "s2" / "SKILL.md"
        s1_md.parent.mkdir()
        s2_md.parent.mkdir()
        s1_md.write_text("---\nname: skill-one\ndescription: s1\n---\n# S1\nold\n", encoding="utf-8")
        s2_md.write_text("---\nname: skill-two\ndescription: s2\n---\n# S2\nold\n", encoding="utf-8")

        r1 = SkillRecord(
            skill_id="s1__v0", name="skill-one", path=str(s1_md), content_hash="h1",
            lineage=SkillLineage(generation=0, origin="IMPORTED"),
        )
        r2 = SkillRecord(
            skill_id="s2__v0", name="skill-two", path=str(s2_md), content_hash="h2",
            lineage=SkillLineage(generation=0, origin="IMPORTED"),
        )
        store.register(r1)
        store.register(r2)

        staging_root = tmp_path / "staging"
        evolved_root = tmp_path / "evolved"

        class _BrokenTrigger:
            def should_trigger(self, _store):
                raise RuntimeError("trigger crash")

        class _TwoCtxTrigger:
            def should_trigger(self, _store):
                return [
                    EvolutionContext(trigger="METRIC", evolution_type="FIX", target_skill=r1, fix_direction="fix1"),
                    EvolutionContext(trigger="METRIC", evolution_type="FIX", target_skill=r2, fix_direction="fix2"),
                ]

        class _PartialCrashEval:
            def evaluate(self, eval_ctx):
                if eval_ctx.candidate.name == "skill-one":
                    raise RuntimeError("eval boom on skill-one")
                return EvalResult(score=0.9)

        class _StubMutatorLLM:
            def invoke(self, _messages):
                return type("R", (), {"content": "# Updated\nnew improved step\n"})()

        mutator = LLMMutator(
            llm=_StubMutatorLLM(),
            staging_root=staging_root,
            evolved_root=evolved_root,
        )
        mgr = EvolutionManager(
            store=store,
            triggers=[_BrokenTrigger(), _TwoCtxTrigger()],
            focuser=IVEFocuser(llm=None),
            mutator=mutator,
            eval_bridge=_PartialCrashEval(),
            gate=ScoreDeltaGate(),
            ratchet=GitRatchet(),
        )
        recs = mgr.run_cycle()
        assert len(recs) == 1
        assert recs[0].skill_name == "skill-two"
        assert store.get_active("skill-two").skill_id == recs[0].created_version_id
        # skill-one 评估失败后 staging 临时目录已被清理，无孤儿文件
        remaining_staging = list(staging_root.glob("*")) if staging_root.exists() else []
        assert remaining_staging == []
    finally:
        store.close()


# ── 4. SkillPostRunWorker 串行顺序、异常容错与安全 shutdown ──────────────


def test_post_run_worker_serial_order_fault_tolerance_and_shutdown_safety(tmp_path: Path) -> None:
    """SkillPostRunWorker 保证严格串行执行、单任务异常不阻断后续任务，且 shutdown 后拒收新任务不死锁。"""
    order: list[str] = []
    active = 0
    max_active = 0
    lock = threading.Lock()

    class _FlakyAnalyzer:
        async def analyze_execution(self, *, task_id, **kwargs):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            try:
                order.append(f"analyze:{task_id}")
                await asyncio.sleep(0.02)
                if task_id == "run-bad":
                    raise RuntimeError("analyzer transient failure")
                return [], []
            finally:
                with lock:
                    active -= 1

    class _FlakyEvo:
        def __init__(self) -> None:
            self.calls = 0

        def run_cycle(self):
            self.calls += 1
            order.append(f"evolve:{self.calls}")
            if self.calls == 1:
                raise RuntimeError("evolution transient failure")
            return []

    (tmp_path / "skills").mkdir()
    cfg = SkillConfig(
        enabled=True,
        db_path=str(tmp_path / "skills.db"),
        skill_dirs=(str(tmp_path / "skills"),),
        include_builtin=False,
        evolve_enabled=True,
        eval_config=SkillEvalConfig(enabled=True, skip_no_skill=False),
    )
    mgr = SkillManager(cfg)
    try:
        evo = _FlakyEvo()
        mgr.set_evolution_manager(evo)
        mgr.set_eval_layer(
            EvalLayer(
                bridge=None,
                judgment_analyzer=_FlakyAnalyzer(),
                task_judge=None,
                runtime_tracker=None,
            )
        )
        worker = SkillPostRunWorker(mgr)
        worker.enqueue(SkillPostRunTask(run_id="run-bad"))
        worker.enqueue(SkillPostRunTask(run_id="run-good-1"))
        worker.enqueue(SkillPostRunTask(run_id="run-good-2"))

        assert worker.flush(timeout=5.0) is True
        worker.shutdown(timeout=2.0)

        # shutdown 后 enqueue 静默忽略且 flush 立即返回 True
        worker.enqueue(SkillPostRunTask(run_id="run-after-shutdown"))
        assert worker.flush(timeout=1.0) is True

        assert max_active == 1
        assert order == [
            "analyze:run-bad",
            "evolve:1",
            "analyze:run-good-1",
            "evolve:2",
            "analyze:run-good-2",
            "evolve:3",
        ]
        assert evo.calls == 3
    finally:
        mgr.store.close()


def test_evolution_persistence_failure_marks_rejected_emits_rejected_and_cleans_orphan(
    tmp_path: Path,
) -> None:
    """promote_candidate 或 create_version 失败时：gate_decision 改为 reject、journal 报 rejected 且清理孤儿晋升文件。"""
    from engram.backend.agents.skill.evolution.manager import EvolutionManager
    from engram.backend.agents.skill.evolution.mutators.llm_mutator import LLMMutator
    from engram.backend.agents.skill.evolution.types import (
        EvalResult,
        EvolutionContext,
        GateDecision,
    )
    from engram.backend.agents.skill.types import SkillLineage, SkillRecord

    staging_root = tmp_path / "staging"
    evolved_root = tmp_path / "evolved"
    skill_md = tmp_path / "skills" / "demo" / "SKILL.md"
    skill_md.parent.mkdir(parents=True)
    skill_md.write_text("---\nname: demo\ndescription: d\n---\n# Demo\nold body\n", encoding="utf-8")

    baseline = SkillRecord(
        skill_id="demo__v0",
        name="demo",
        path=str(skill_md),
        content_hash="h0",
        is_active=True,
        lineage=SkillLineage(origin="BUILTIN", version_hash="h0"),
        description="d",
    )

    class _FakeLLM:
        def invoke(self, _msgs):
            class _Resp:
                content = "# Demo\nnew body line\n"

            return _Resp()

    class _AlwaysAcceptGate:
        def decide(self, *args, **kwargs):
            return GateDecision(recommendation="accept", reason="good")

    class _AlwaysPassEval:
        def evaluate(self, _ctx):
            return EvalResult(score=1.0, recommendation="accept")

    class _PassThroughFocuser:
        def focus(self, ctx, _store):
            return ctx

    class _Journal:
        def __init__(self) -> None:
            self.events: list[tuple[str, dict]] = []

        def append(self, event_type: str, payload: dict) -> None:
            self.events.append((event_type, payload))

    # Case 1: promote_candidate 成功落盘后 create_version 抛错 -> 必须回滚孤儿目录并标记 reject
    store = SQLiteSkillStore(tmp_path / "skills.db")
    try:
        store.register(baseline)
        journal1 = _Journal()
        mutator = LLMMutator(
            llm=_FakeLLM(),
            staging_root=staging_root,
            evolved_root=evolved_root,
        )

        class _FailingCreateVersionStore:
            def __init__(self, inner: SQLiteSkillStore) -> None:
                self._inner = inner
                self.recorded: list = []

            def create_version(self, *args, **kwargs):
                raise RuntimeError("sqlite disk full")

            def record_evolution(self, rec) -> None:
                self.recorded.append(rec)

            def __getattr__(self, item: str):
                return getattr(self._inner, item)

        failing_store = _FailingCreateVersionStore(store)
        evo_mgr = EvolutionManager(
            store=failing_store,
            triggers=[],
            focuser=_PassThroughFocuser(),
            mutator=mutator,
            eval_bridge=_AlwaysPassEval(),
            gate=_AlwaysAcceptGate(),
            llm=_FakeLLM(),
            journal=journal1,
        )
        ctx = EvolutionContext(
            trigger="METRIC",
            evolution_type="FIX",
            target_skill=baseline,
            fix_direction="fix body",
        )
        rec = evo_mgr._run_evolution(ctx)
        assert rec is not None

        assert rec.gate_decision == "reject"
        assert rec.created_version_id is None
        assert failing_store.recorded[-1].gate_decision == "reject"
        assert journal1.events[-1][0] == "skill.evolve_rejected"
        # 孤儿晋升目录已回滚清理，staging 也为空
        assert list(evolved_root.glob("*")) == []
        assert list(staging_root.glob("*")) == []

        # Case 2: promote_candidate 本身失败 -> gate_decision == "reject" 且 journal 报 rejected
        journal2 = _Journal()

        class _FailingPromoteMutator(LLMMutator):
            def promote_candidate(self, candidate: SkillRecord) -> SkillRecord:
                raise OSError("disk permission denied")

        evo_mgr2 = EvolutionManager(
            store=store,
            triggers=[],
            focuser=_PassThroughFocuser(),
            mutator=_FailingPromoteMutator(
                llm=_FakeLLM(),
                staging_root=staging_root,
                evolved_root=evolved_root,
            ),
            eval_bridge=_AlwaysPassEval(),
            gate=_AlwaysAcceptGate(),
            llm=_FakeLLM(),
            journal=journal2,
        )
        rec2 = evo_mgr2._run_evolution(ctx)
        assert rec2 is not None
        assert rec2.gate_decision == "reject"
        assert rec2.created_version_id is None
        assert journal2.events[-1][0] == "skill.evolve_rejected"
        assert list(staging_root.glob("*")) == []

        # Case 3: promote_candidate 复制中途失败（写完部分 tmp 文件后抛 OSError）-> 目标目录零孤儿残留
        import shutil as _shutil
        from unittest.mock import patch as _patch

        mutator3 = LLMMutator(
            llm=_FakeLLM(),
            staging_root=staging_root,
            evolved_root=evolved_root,
        )
        cand, _diff = mutator3.mutate(ctx)

        def _partial_fail_copy(src, dst, *args, **kwargs):
            Path(dst).write_text("partial-corrupted-bytes", encoding="utf-8")
            raise OSError("simulated mid-copy IO failure")

        with _patch.object(_shutil, "copy2", side_effect=_partial_fail_copy):
            with pytest.raises(OSError, match="mid-copy"):
                mutator3.promote_candidate(cand)
        assert list(evolved_root.glob("*")) == []
        mutator3.cleanup_staging(cand)

        # Case 4: CLI /skill evolve 与 /skill evolve new 在持久化失败(decision=reject)时绝不输出绿色成功文案
        from types import SimpleNamespace
        from engram.backend.app.cli.commands import _cmd_skill
        from engram.backend.agents.skill.evolution.types import EvolutionRecord

        printed: list[str] = []

        class _FakeConsole:
            def print(self, msg: str) -> None:
                printed.append(msg)

        rejected_evolve_rec = EvolutionRecord(
            evolution_id="evo_rej1",
            skill_name="demo",
            evolution_type="FIX",
            trigger="METRIC",
            baseline_id="demo__v0",
            candidate_id="demo__cand",
            failure_focus="fix",
            mutation_diff="+x",
            eval_score=0.9,
            gate_decision="reject",
            created_version_id=None,
            timestamp="2026-12-05T00:00:00Z",
        )
        rejected_cap_rec = EvolutionRecord(
            evolution_id="evo_rej2",
            skill_name="new-skill",
            evolution_type="CAPTURED",
            trigger="CAPTURE",
            baseline_id=None,
            candidate_id="new-skill__cand",
            failure_focus="pat",
            mutation_diff="+y",
            eval_score=0.9,
            gate_decision="reject",
            created_version_id=None,
            timestamp="2026-12-05T00:00:00Z",
        )
        from engram.backend.app.gateway.skill_api import _serialize_evolution_record

        def _fake_evolve_skills(
            *,
            mode: str = "cycle",
            skill_name: str | None = None,
            pattern: str | None = None,
        ) -> dict:
            if mode == "capture":
                return _serialize_evolution_record(rejected_cap_rec)
            return _serialize_evolution_record(rejected_evolve_rec)

        fake_gateway = SimpleNamespace(evolve_skills=_fake_evolve_skills)
        _cmd_skill(
            SimpleNamespace(
                arg="evolve demo",
                console=_FakeConsole(),
                state={},
                gateway=fake_gateway,
            )
        )
        _cmd_skill(
            SimpleNamespace(
                arg="evolve new new-skill reusable pattern",
                console=_FakeConsole(),
                state={},
                gateway=fake_gateway,
            )
        )
        assert any("Evolution rejected" in line for line in printed)
        assert any("Capture rejected" in line for line in printed)
        assert not any("[green]Evolved" in line or "[green]Captured" in line for line in printed)
    finally:
        store.close()
