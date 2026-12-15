"""E2 store skill_evolutions 表单测 — PostgreSQL 持久化 + 历史回溯 + 幂等建表。"""
from __future__ import annotations

from engram.backend.agents.runtime.pg_pool import get_component_schema_version
from engram.backend.agents.skill.evolution.types import EvolutionRecord
from engram.backend.agents.skill.store import PGSkillStore


def _record(
    evolution_id: str = "e1",
    skill_name: str = "sv",
    evolution_type: str = "FIX",
    timestamp: str = "2026-07-17T10:00:00",
    eval_score: float = 0.8,
    gate_decision: str = "accept",
) -> EvolutionRecord:
    return EvolutionRecord(
        evolution_id=evolution_id,
        skill_name=skill_name,
        evolution_type=evolution_type,
        trigger="METRIC",
        baseline_id="sv__imp_a1b2",
        candidate_id="sv__v1_x",
        failure_focus="指令不清",
        mutation_diff="- old\n+ new",
        eval_score=eval_score,
        gate_decision=gate_decision,
        created_version_id="sv__v1_x" if gate_decision == "accept" else None,
        timestamp=timestamp,
    )


def test_record_evolution_persists(pg_pool):
    store = PGSkillStore(pool=pg_pool)
    rec = _record()
    sid = store.record_evolution(rec)
    assert sid == "e1"

    history = store.get_evolution_history("sv")
    assert len(history) == 1
    row = history[0]
    assert row["evolution_id"] == "e1"
    assert row["skill_name"] == "sv"
    assert row["evolution_type"] == "FIX"
    assert row["trigger"] == "METRIC"
    assert row["baseline_id"] == "sv__imp_a1b2"
    assert row["candidate_id"] == "sv__v1_x"
    assert row["failure_focus"] == "指令不清"
    assert row["eval_score"] == 0.8
    assert row["gate_decision"] == "accept"
    assert row["created_version_id"] == "sv__v1_x"
    store.close()


def test_record_evolution_captured_no_baseline(pg_pool):
    """CAPTURED：baseline_id=None。"""
    store = PGSkillStore(pool=pg_pool)
    rec = EvolutionRecord(
        evolution_id="e2", skill_name="source-cross-check", evolution_type="CAPTURED",
        trigger="CAPTURE", baseline_id=None, candidate_id="scc__v1",
        failure_focus="信源交叉核验模式", mutation_diff="+ full",
        eval_score=0.75, gate_decision="accept", created_version_id="scc__v1",
        timestamp="t",
    )
    store.record_evolution(rec)
    history = store.get_evolution_history("source-cross-check")
    assert history[0]["baseline_id"] is None
    assert history[0]["evolution_type"] == "CAPTURED"
    store.close()


def test_get_evolution_history_order_desc(pg_pool):
    """降序：最新 timestamp 在前。"""
    store = PGSkillStore(pool=pg_pool)
    store.record_evolution(_record("e1", timestamp="2026-07-17T10:00:00"))
    store.record_evolution(_record("e2", timestamp="2026-07-17T12:00:00"))
    store.record_evolution(_record("e3", timestamp="2026-07-17T11:00:00"))

    history = store.get_evolution_history("sv")
    assert [h["evolution_id"] for h in history] == ["e2", "e3", "e1"]
    store.close()


def test_get_evolution_history_limit(pg_pool):
    store = PGSkillStore(pool=pg_pool)
    for i in range(5):
        store.record_evolution(_record(f"e{i}", timestamp=f"2026-07-17T10:0{i}:00"))
    history = store.get_evolution_history("sv", limit=2)
    assert len(history) == 2
    store.close()


def test_get_evolution_history_empty(pg_pool):
    store = PGSkillStore(pool=pg_pool)
    assert store.get_evolution_history("nonexistent") == []
    store.close()


def test_record_evolution_replace_same_id(pg_pool):
    """同 evolution_id upsert 覆盖。"""
    store = PGSkillStore(pool=pg_pool)
    store.record_evolution(_record("e1", eval_score=0.5, gate_decision="reject", timestamp="t1"))
    store.record_evolution(_record("e1", eval_score=0.9, gate_decision="accept", timestamp="t2"))
    history = store.get_evolution_history("sv")
    assert len(history) == 1
    assert history[0]["eval_score"] == 0.9
    assert history[0]["gate_decision"] == "accept"
    store.close()


def test_schema_version_and_idempotent(pg_pool):
    """重复实例化幂等且版本号为 3。"""
    PGSkillStore(pool=pg_pool).close()
    store2 = PGSkillStore(pool=pg_pool)
    with pg_pool.connection() as conn:
        assert get_component_schema_version(conn, "skill") == 3
    store2.record_evolution(_record("e1"))
    assert len(store2.get_evolution_history("sv")) == 1
    store2.close()


def test_discover_on_restart_preserves_active_evolved_version(tmp_path, pg_isolated_dsn):
    """重启后重扫原始 skills 目录不会覆盖或取消已激活的演化版本。"""
    skills_dir = tmp_path / "skills" / "sv"
    skills_dir.mkdir(parents=True)
    orig_md = skills_dir / "SKILL.md"
    orig_md.write_text("---\nname: sv\ndescription: v0\n---\n# v0\n", encoding="utf-8")

    evolved_md = tmp_path / ".engram" / "skills_evolved" / "sv__cand_1" / "SKILL.md"
    evolved_md.parent.mkdir(parents=True)
    evolved_md.write_text("---\nname: sv\ndescription: v0\n---\n# v1\n", encoding="utf-8")

    store1 = PGSkillStore(pg_isolated_dsn)
    discovered = store1.discover([tmp_path / "skills"], origin="IMPORTED")
    assert len(discovered) == 1
    v0 = discovered[0]

    from engram.backend.agents.skill.types import SkillLineage, SkillRecord

    v1 = SkillRecord(
        skill_id="sv__cand_1", name="sv", path=str(evolved_md), content_hash="h_v1",
        is_active=False,
        lineage=SkillLineage(parent_skill_ids=(v0.skill_id,), generation=1, origin="FIXED"),
        description="v0",
    )
    store1.create_version(v0.skill_id, v1, "FIXED")
    assert store1.get_active("sv").skill_id == "sv__cand_1"
    store1.close()

    store2 = PGSkillStore(pg_isolated_dsn)
    for rec in store2.discover([tmp_path / "skills"], origin="IMPORTED"):
        store2.register(rec)
    active = store2.get_active("sv")
    assert active is not None
    assert active.skill_id == "sv__cand_1"
    assert store2.get(v0.skill_id).is_active is False
    store2.close()
