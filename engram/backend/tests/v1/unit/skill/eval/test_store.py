"""L3 eval store 持久化单测（PostgreSQL）— schema + CRUD。"""
from __future__ import annotations

import pytest

from engram.backend.agents.runtime.pg_pool import get_component_schema_version
from engram.backend.agents.skill.eval.types import (
    EvalRun,
    SkillJudgment,
    TaskQualityScore,
)
from engram.backend.agents.skill.store import PGSkillStore


@pytest.fixture()
def store(pg_pool) -> PGSkillStore:
    return PGSkillStore(pool=pg_pool)


def _make_judgment(jid: str = "j1", skill_applied: bool = True) -> SkillJudgment:
    return SkillJudgment(
        judgment_id=jid,
        skill_id="skill-1__v0_abc",
        skill_name="test-skill",
        task_id="task-1",
        skill_applied=skill_applied,
        deviation_note="skipped validate step",
        timestamp="2026-07-21T10:00:00Z",
    )


def _make_score(sid: str = "q1") -> TaskQualityScore:
    return TaskQualityScore(
        score_id=sid,
        task_id="task-1",
        task_completion=0.9,
        response_quality=0.8,
        efficiency=0.7,
        tool_usage=0.8,
        overall_score=0.835,
        rationale="good analysis",
        timestamp="2026-07-21T10:00:00Z",
    )


def _make_run(rid: str = "e1") -> EvalRun:
    return EvalRun(
        eval_run_id=rid,
        eval_layer="execution",
        skill_ids=("skill-1__v0_abc",),
        candidate_id=None,
        baseline_id=None,
        result_json='{"score": 0.875}',
        timestamp="2026-07-21T10:00:00Z",
    )


def test_schema_version_is_3(store: PGSkillStore, pg_pool):
    with pg_pool.connection() as conn:
        assert get_component_schema_version(conn, "skill") == 3


def test_three_eval_tables_exist(store: PGSkillStore, pg_pool):
    with pg_pool.connection() as conn:
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()"
            ).fetchall()
        }
    assert "skill_eval_judgments" in tables
    assert "task_quality_scores" in tables
    assert "skill_eval_runs" in tables


def test_existing_tables_preserved(store: PGSkillStore, pg_pool):
    with pg_pool.connection() as conn:
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()"
            ).fetchall()
        }
    assert "skill_records" in tables
    assert "skill_lineage_parents" in tables
    assert "skill_judgments" in tables
    assert "skill_evolutions" in tables


def test_save_and_get_judgment(store: PGSkillStore):
    j = _make_judgment()
    jid = store.save_judgment(j)
    assert jid == "j1"

    got = store.get_judgments("skill-1__v0_abc")
    assert len(got) == 1
    assert got[0].judgment_id == "j1"
    assert got[0].skill_applied is True
    assert got[0].deviation_note == "skipped validate step"


def test_get_judgments_empty(store: PGSkillStore):
    got = store.get_judgments("nonexistent")
    assert got == []


def test_get_judgments_limit(store: PGSkillStore):
    for i in range(5):
        store.save_judgment(_make_judgment(jid=f"j{i}", skill_applied=bool(i % 2)))
    got = store.get_judgments("skill-1__v0_abc", limit=3)
    assert len(got) == 3


def test_save_judgment_applied_false(store: PGSkillStore):
    j = _make_judgment(jid="j_false", skill_applied=False)
    store.save_judgment(j)
    got = store.get_judgments("skill-1__v0_abc")
    assert any(not g.skill_applied for g in got)


def test_save_judgment_overwrite(store: PGSkillStore):
    store.save_judgment(_make_judgment(jid="j1", skill_applied=True))
    store.save_judgment(_make_judgment(jid="j1", skill_applied=False))
    got = store.get_judgments("skill-1__v0_abc")
    assert len(got) == 1
    assert got[0].skill_applied is False


def test_save_and_get_task_score(store: PGSkillStore):
    s = _make_score()
    sid = store.save_task_score(s)
    assert sid == "q1"

    got = store.get_task_scores("task-1")
    assert got is not None
    assert got.overall_score == pytest.approx(0.835)
    assert got.rationale == "good analysis"


def test_get_task_score_none(store: PGSkillStore):
    got = store.get_task_scores("nonexistent")
    assert got is None


def test_save_eval_run(store: PGSkillStore, pg_pool):
    from psycopg.rows import dict_row

    run = _make_run()
    rid = store.save_eval_run(run)
    assert rid == "e1"

    with pg_pool.connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            row = cur.execute(
                "SELECT * FROM skill_eval_runs WHERE eval_run_id = %s", ("e1",)
            ).fetchone()
    assert row is not None
    assert row["eval_layer"] == "execution"
    assert row["result_json"] == '{"score": 0.875}'


def test_save_eval_run_response_layer(store: PGSkillStore, pg_pool):
    from psycopg.rows import dict_row

    run = EvalRun(
        eval_run_id="e2",
        eval_layer="response",
        skill_ids=("skill-1",),
        candidate_id="cand-1",
        baseline_id="base-1",
        result_json='{"score": 0.9}',
        timestamp="2026-07-21T11:00:00Z",
    )
    store.save_eval_run(run)
    with pg_pool.connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            row = cur.execute(
                "SELECT * FROM skill_eval_runs WHERE eval_run_id = %s", ("e2",)
            ).fetchone()
    assert row is not None
    assert row["candidate_id"] == "cand-1"
    assert row["baseline_id"] == "base-1"
