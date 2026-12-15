"""SkillStore — PostgreSQL（psycopg_pool）+ version DAG + 4 计数器打点。

INVARIANT:
- 内容/索引分离：只存 path + content_hash，SKILL.md 全文留文件（source of truth）
- 统一连接 PostgreSQL（默认复用共享 ``ConnectionPool``，由 ``ENGRAM_PG_DSN`` 驱动）
- schema 版本记录在 ``engram_schema_versions(component='skill')``，幂等建表
- is_active 单指针：每 name 仅 1 active，回滚切指针不删除
- 4 计数器 programmatic 打点（record_selection / record_outcome）
- ``InMemorySkillStore`` 专供无数据库的上层逻辑单测注入
"""
from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from engram.backend.agents.journal.events import utc_now_iso
from engram.backend.agents.runtime.pg_pool import (
    ensure_component_schema,
    resolve_pg_pool,
)
from engram.backend.agents.skill.types import (
    SkillHealth,
    SkillLineage,
    SkillMetrics,
    SkillRecord,
)

if TYPE_CHECKING:
    from psycopg_pool import ConnectionPool

    from engram.backend.agents.skill.eval.types import (
        EvalRun,
        SkillJudgment as EvalSkillJudgment,
        TaskQualityScore,
    )
    from engram.backend.agents.skill.evolution.types import EvolutionRecord

logger = logging.getLogger(__name__)

_SCHEMA_VERSION = 3
SKILL_SCHEMA_VERSION = _SCHEMA_VERSION

_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS skill_records (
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
    """,
    "CREATE INDEX IF NOT EXISTS idx_sr_name   ON skill_records(name)",
    "CREATE INDEX IF NOT EXISTS idx_sr_active ON skill_records(is_active)",
    """
    CREATE TABLE IF NOT EXISTS skill_lineage_parents (
        skill_id        TEXT NOT NULL,
        parent_skill_id TEXT NOT NULL,
        PRIMARY KEY (skill_id, parent_skill_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS skill_judgments (
        id              BIGSERIAL PRIMARY KEY,
        run_id          TEXT NOT NULL,
        skill_id        TEXT NOT NULL,
        applied         INTEGER,
        task_completed  INTEGER NOT NULL DEFAULT 0,
        ts              TEXT NOT NULL,
        note            TEXT NOT NULL DEFAULT ''
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sj_skill ON skill_judgments(skill_id)",
    "CREATE INDEX IF NOT EXISTS idx_sj_run   ON skill_judgments(run_id)",
    """
    CREATE TABLE IF NOT EXISTS skill_evolutions (
        evolution_id        TEXT PRIMARY KEY,
        skill_name          TEXT NOT NULL,
        evolution_type      TEXT NOT NULL,
        trigger             TEXT NOT NULL,
        baseline_id         TEXT,
        candidate_id        TEXT NOT NULL,
        failure_focus       TEXT NOT NULL DEFAULT '',
        mutation_diff       TEXT NOT NULL DEFAULT '',
        eval_score          DOUBLE PRECISION NOT NULL DEFAULT 0.0,
        gate_decision       TEXT NOT NULL,
        created_version_id  TEXT,
        timestamp           TEXT NOT NULL DEFAULT ''
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_se_skill ON skill_evolutions(skill_name, timestamp)",
    """
    CREATE TABLE IF NOT EXISTS skill_eval_judgments (
        judgment_id    TEXT PRIMARY KEY,
        skill_id       TEXT NOT NULL,
        skill_name     TEXT NOT NULL,
        task_id        TEXT NOT NULL,
        skill_applied  INTEGER NOT NULL,
        deviation_note TEXT NOT NULL DEFAULT '',
        timestamp      TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sej_skill ON skill_eval_judgments(skill_id, timestamp)",
    """
    CREATE TABLE IF NOT EXISTS task_quality_scores (
        score_id         TEXT PRIMARY KEY,
        task_id          TEXT NOT NULL,
        task_completion  DOUBLE PRECISION NOT NULL,
        response_quality DOUBLE PRECISION NOT NULL,
        efficiency       DOUBLE PRECISION NOT NULL,
        tool_usage       DOUBLE PRECISION NOT NULL,
        overall_score    DOUBLE PRECISION NOT NULL,
        rationale        TEXT NOT NULL DEFAULT '',
        timestamp        TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_tqs_task ON task_quality_scores(task_id)",
    """
    CREATE TABLE IF NOT EXISTS skill_eval_runs (
        eval_run_id   TEXT PRIMARY KEY,
        eval_layer    TEXT NOT NULL,
        skill_ids     TEXT NOT NULL,
        candidate_id  TEXT,
        baseline_id   TEXT,
        result_json   TEXT NOT NULL DEFAULT '',
        timestamp     TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ser_layer ON skill_eval_runs(eval_layer, timestamp)",
)


class SkillStore(Protocol):
    """基础层存储接口（生产使用 ``PGSkillStore``，无 DB 单测可注入 ``InMemorySkillStore``）。

    INVARIANT:
    - 内容/索引分离：只存 path + content_hash，SKILL.md 全文留文件
    - is_active 单指针：每 name 仅 1 active，rollback 切指针不删除
    - version DAG：create_version 建 new node + 旧 node deactive + lineage_parents
    """

    # 注册 / 发现
    def register(self, record: SkillRecord) -> str: ...
    def discover(self, dirs: list[Path], origin: str = "IMPORTED") -> list[SkillRecord]: ...
    def get(self, skill_id: str) -> SkillRecord | None: ...
    def get_active(self, name: str) -> SkillRecord | None: ...
    def list_active(self) -> list[SkillRecord]: ...
    def set_enabled(self, skill_id: str, enabled: bool) -> bool: ...

    # version DAG
    def create_version(self, parent_id: str, record: SkillRecord, origin: str) -> str: ...
    def get_versions(self, name: str) -> list[SkillRecord]: ...
    def rollback(self, skill_id: str) -> None: ...

    # quality metrics 打点（基础层，L2/L3 只读）
    def record_selection(self, skill_id: str) -> None: ...
    def record_outcome(
        self,
        skill_id: str,
        run_id: str,
        applied: bool | None,
        task_completed: bool,
        note: str = "",
    ) -> None: ...
    def get_metrics(self, skill_id: str) -> SkillMetrics | None: ...
    def get_top_skills(
        self,
        n: int,
        metric: str = "effective_rate",
        min_selections: int = 5,
    ) -> list[SkillRecord]: ...
    def health_check(
        self,
        threshold: float = 0.4,
        min_selections: int = 5,
    ) -> list[SkillHealth]: ...

    # evolution 实验记录（Layer 2 写，本层持久化；record duck-type，history 返 dict 供 L2 包装）
    def record_evolution(self, record: "EvolutionRecord") -> str: ...
    def get_evolution_history(
        self, skill_name: str, limit: int = 20,
    ) -> list[dict[str, Any]]: ...


class PGSkillStore:
    """skill 基础层 PostgreSQL 存储（7 张表 + version DAG + 4 计数器打点）。"""

    def __init__(
        self,
        dsn: str | None = None,
        *,
        pool: ConnectionPool | None = None,
        min_size: int = 1,
        max_size: int = 5,
    ) -> None:
        self._pool, self._owns_pool = resolve_pg_pool(
            dsn, pool=pool, min_size=min_size, max_size=max_size,
        )
        try:
            with self._pool.connection() as conn:
                ensure_component_schema(conn, "skill", _SCHEMA_VERSION, _SCHEMA_STATEMENTS)
        except Exception:
            if self._owns_pool:
                self._pool.close()
            raise

    # ── 注册 / 发现 ──────────────────────────────────────────

    def register(self, record: SkillRecord) -> str:
        """幂等注册。ON CONFLICT DO NOTHING；已存在 skill_id 返回现有不覆盖。"""
        now = utc_now_iso()
        with self._pool.connection() as conn, conn.transaction():
            conn.execute(
                """
                INSERT INTO skill_records
                    (skill_id, name, path, content_hash, is_active,
                     generation, origin, created_by, description,
                     allowed_tools, enabled, created_at, last_updated)
                VALUES (%s, %s, %s, %s, 1, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (skill_id) DO NOTHING
                """,
                (
                    record.skill_id,
                    record.name,
                    record.path,
                    record.content_hash,
                    record.lineage.generation,
                    record.lineage.origin,
                    record.lineage.created_by,
                    record.description,
                    json.dumps(list(record.allowed_tools)),
                    1 if record.enabled else 0,
                    now,
                    now,
                ),
            )
            if record.lineage.parent_skill_ids:
                for pid in record.lineage.parent_skill_ids:
                    conn.execute(
                        """
                        INSERT INTO skill_lineage_parents (skill_id, parent_skill_id)
                        VALUES (%s, %s)
                        ON CONFLICT (skill_id, parent_skill_id) DO NOTHING
                        """,
                        (record.skill_id, pid),
                    )
        return record.skill_id

    def get(self, skill_id: str) -> SkillRecord | None:
        """查单条。还原 allowed_tools tuple + lineage parent_skill_ids。"""
        from psycopg.rows import dict_row

        with self._pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                row = cur.execute(
                    "SELECT * FROM skill_records WHERE skill_id = %s",
                    (skill_id,),
                ).fetchone()
            if row is None:
                return None
            return self._row_to_record(conn, row)

    def get_active(self, name: str) -> SkillRecord | None:
        """查 name 的 active 版本（is_active=1）。"""
        from psycopg.rows import dict_row

        with self._pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                row = cur.execute(
                    "SELECT * FROM skill_records WHERE name = %s AND is_active = 1",
                    (name,),
                ).fetchone()
            return self._row_to_record(conn, row) if row else None

    def list_active(self) -> list[SkillRecord]:
        """所有 is_active=1 的 skill。"""
        from psycopg.rows import dict_row

        with self._pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                rows = cur.execute(
                    "SELECT * FROM skill_records WHERE is_active = 1"
                ).fetchall()
            return [self._row_to_record(conn, r) for r in rows]

    def set_enabled(self, skill_id: str, enabled: bool) -> bool:
        """运行时持久 enable/disable。UPDATE enabled WHERE skill_id，返命中。"""
        with self._pool.connection() as conn, conn.transaction():
            cur = conn.execute(
                "UPDATE skill_records SET enabled = %s WHERE skill_id = %s",
                (1 if enabled else 0, skill_id),
            )
            return (cur.rowcount or 0) > 0

    def discover(self, dirs: list[Path], origin: str = "IMPORTED") -> list[SkillRecord]:
        """扫描 dirs 找 SKILL.md，parse（origin）→ upsert → 返回列表。"""
        from engram.backend.agents.skill.parser import parse_skill_file

        results: list[SkillRecord] = []
        for d in dirs:
            for skill_md in Path(d).rglob("SKILL.md"):
                record = parse_skill_file(skill_md, origin=origin)
                self._upsert_record(record)
                results.append(record)
        return results

    def _upsert_record(self, record: SkillRecord) -> None:
        """INSERT ON CONFLICT DO NOTHING；已存在则 UPDATE 同步文件变更（保留运行时 enabled）。"""
        now = utc_now_iso()
        with self._pool.connection() as conn, conn.transaction():
            has_other_active = bool(
                conn.execute(
                    """
                    SELECT 1 FROM skill_records
                    WHERE name = %s AND is_active = 1 AND skill_id <> %s
                    LIMIT 1
                    """,
                    (record.name, record.skill_id),
                ).fetchone()
            )
            initial_active = 0 if has_other_active else 1
            cur = conn.execute(
                """
                INSERT INTO skill_records
                    (skill_id, name, path, content_hash, is_active,
                     generation, origin, created_by, description,
                     allowed_tools, enabled, created_at, last_updated)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (skill_id) DO NOTHING
                """,
                (
                    record.skill_id,
                    record.name,
                    record.path,
                    record.content_hash,
                    initial_active,
                    record.lineage.generation,
                    record.lineage.origin,
                    record.lineage.created_by,
                    record.description,
                    json.dumps(list(record.allowed_tools)),
                    1 if record.enabled else 0,
                    now,
                    now,
                ),
            )
            if (cur.rowcount or 0) == 0:
                conn.execute(
                    """
                    UPDATE skill_records
                    SET path = %s,
                        content_hash = %s,
                        description = %s,
                        allowed_tools = %s,
                        last_updated = %s
                    WHERE skill_id = %s
                    """,
                    (
                        record.path,
                        record.content_hash,
                        record.description,
                        json.dumps(list(record.allowed_tools)),
                        now,
                        record.skill_id,
                    ),
                )
            if record.lineage.parent_skill_ids:
                for pid in record.lineage.parent_skill_ids:
                    conn.execute(
                        """
                        INSERT INTO skill_lineage_parents (skill_id, parent_skill_id)
                        VALUES (%s, %s)
                        ON CONFLICT (skill_id, parent_skill_id) DO NOTHING
                        """,
                        (record.skill_id, pid),
                    )

    # ── version DAG ──────────────────────────────────────────

    def create_version(self, parent_id: str, record: SkillRecord, origin: str) -> str:
        """建新 version node。新 is_active=1 + 同名旧 is_active=0 + lineage_parents。"""
        ts = utc_now_iso()
        with self._pool.connection() as conn, conn.transaction():
            cur = conn.execute(
                """
                INSERT INTO skill_records
                    (skill_id, name, path, content_hash, is_active,
                     generation, origin, created_by, description,
                     allowed_tools, enabled, created_at, last_updated)
                VALUES (%s, %s, %s, %s, 1, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (skill_id) DO NOTHING
                """,
                (
                    record.skill_id,
                    record.name,
                    record.path,
                    record.content_hash,
                    record.lineage.generation,
                    origin,
                    record.lineage.created_by,
                    record.description,
                    json.dumps(list(record.allowed_tools)),
                    1 if record.enabled else 0,
                    ts,
                    ts,
                ),
            )
            if (cur.rowcount or 0) == 0:
                raise ValueError(f"skill_id already exists: {record.skill_id}")
            conn.execute(
                "UPDATE skill_records SET is_active = 0 WHERE name = %s AND skill_id <> %s",
                (record.name, record.skill_id),
            )
            conn.execute(
                """
                INSERT INTO skill_lineage_parents (skill_id, parent_skill_id)
                VALUES (%s, %s)
                ON CONFLICT (skill_id, parent_skill_id) DO NOTHING
                """,
                (record.skill_id, parent_id),
            )
        return record.skill_id

    def get_versions(self, name: str) -> list[SkillRecord]:
        """返回 name 所有版本，ORDER BY generation ASC。"""
        from psycopg.rows import dict_row

        with self._pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                rows = cur.execute(
                    "SELECT * FROM skill_records WHERE name = %s ORDER BY generation ASC",
                    (name,),
                ).fetchall()
            return [self._row_to_record(conn, r) for r in rows]

    def rollback(self, skill_id: str) -> None:
        """激活指定 node + 同名其他 node deactive。不删除任何行。"""
        with self._pool.connection() as conn, conn.transaction():
            row = conn.execute(
                "SELECT name FROM skill_records WHERE skill_id = %s",
                (skill_id,),
            ).fetchone()
            if row is None:
                return
            name = row[0]
            conn.execute(
                "UPDATE skill_records SET is_active = 1 WHERE skill_id = %s",
                (skill_id,),
            )
            conn.execute(
                "UPDATE skill_records SET is_active = 0 WHERE name = %s AND skill_id <> %s",
                (name, skill_id),
            )

    # ── quality metrics 打点 / 查询 ──────────────────────────

    def record_selection(self, skill_id: str) -> None:
        """total_selections += 1。skill_id 不存在时静默。"""
        with self._pool.connection() as conn, conn.transaction():
            conn.execute(
                """
                UPDATE skill_records
                SET total_selections = total_selections + 1,
                    last_updated = %s
                WHERE skill_id = %s
                """,
                (utc_now_iso(), skill_id),
            )

    def record_outcome(
        self,
        skill_id: str,
        run_id: str,
        applied: bool | None,
        task_completed: bool,
        note: str = "",
    ) -> None:
        """归因打点：applied 混合 + task_completed run 级。原子事务。"""
        now = utc_now_iso()
        with self._pool.connection() as conn, conn.transaction():
            exists = conn.execute(
                "SELECT 1 FROM skill_records WHERE skill_id = %s",
                (skill_id,),
            ).fetchone()
            if exists is None:
                return

            inc_applied = 1 if applied is True else 0
            inc_completion = 1 if (applied is True and task_completed) else 0
            inc_fallback = 1 if (applied is False and not task_completed) else 0

            conn.execute(
                """
                UPDATE skill_records
                SET total_applied = total_applied + %s,
                    total_completions = total_completions + %s,
                    total_fallbacks = total_fallbacks + %s,
                    last_updated = %s
                WHERE skill_id = %s
                """,
                (inc_applied, inc_completion, inc_fallback, now, skill_id),
            )
            conn.execute(
                """
                INSERT INTO skill_judgments
                    (run_id, skill_id, applied, task_completed, ts, note)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (
                    run_id,
                    skill_id,
                    None if applied is None else (1 if applied else 0),
                    1 if task_completed else 0,
                    now,
                    note,
                ),
            )

    def get_metrics(self, skill_id: str) -> SkillMetrics | None:
        """读 4 计数器，算 4 rate（零除保护）。不存在返 None。"""
        with self._pool.connection() as conn:
            row = conn.execute(
                """
                SELECT total_selections, total_applied, total_completions, total_fallbacks
                FROM skill_records WHERE skill_id = %s
                """,
                (skill_id,),
            ).fetchone()
        if row is None:
            return None
        sel, app, comp, fb = int(row[0]), int(row[1]), int(row[2]), int(row[3])
        return SkillMetrics(
            skill_id=skill_id,
            selections=sel,
            applied=app,
            completions=comp,
            fallbacks=fb,
            applied_rate=app / sel if sel else 0.0,
            completion_rate=comp / app if app else 0.0,
            effective_rate=comp / sel if sel else 0.0,
            fallback_rate=fb / sel if sel else 0.0,
        )

    def get_top_skills(
        self,
        n: int,
        metric: str = "effective_rate",
        min_selections: int = 5,
    ) -> list[SkillRecord]:
        """按 metric 降序返 top n active skill。"""
        from psycopg.rows import dict_row

        with self._pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                rows = cur.execute(
                    """
                    SELECT * FROM skill_records
                    WHERE is_active = 1 AND total_selections >= %s
                    """,
                    (min_selections,),
                ).fetchall()
            records = [self._row_to_record(conn, r) for r in rows]
        records.sort(key=lambda r: getattr(r, metric), reverse=True)
        return records[:n]

    def health_check(
        self,
        threshold: float = 0.4,
        min_selections: int = 5,
    ) -> list[SkillHealth]:
        """标 degraded = effective_rate < threshold AND selections >= min。"""
        results: list[SkillHealth] = []
        for rec in self.list_active():
            degraded = (
                rec.total_selections >= min_selections
                and rec.effective_rate < threshold
            )
            results.append(SkillHealth(
                skill_id=rec.skill_id,
                name=rec.name,
                effective_rate=rec.effective_rate,
                fallback_rate=rec.fallback_rate,
                total_selections=rec.total_selections,
                degraded=degraded,
            ))
        return results

    # ── evolution 实验记录（Layer 2 写，本层持久化）──────────

    def record_evolution(self, record: "EvolutionRecord") -> str:
        """写 skill_evolutions 表（upsert）。"""
        with self._pool.connection() as conn, conn.transaction():
            conn.execute(
                """
                INSERT INTO skill_evolutions
                    (evolution_id, skill_name, evolution_type, trigger, baseline_id,
                     candidate_id, failure_focus, mutation_diff, eval_score,
                     gate_decision, created_version_id, timestamp)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (evolution_id) DO UPDATE SET
                    skill_name = EXCLUDED.skill_name,
                    evolution_type = EXCLUDED.evolution_type,
                    trigger = EXCLUDED.trigger,
                    baseline_id = EXCLUDED.baseline_id,
                    candidate_id = EXCLUDED.candidate_id,
                    failure_focus = EXCLUDED.failure_focus,
                    mutation_diff = EXCLUDED.mutation_diff,
                    eval_score = EXCLUDED.eval_score,
                    gate_decision = EXCLUDED.gate_decision,
                    created_version_id = EXCLUDED.created_version_id,
                    timestamp = EXCLUDED.timestamp
                """,
                (
                    record.evolution_id,
                    record.skill_name,
                    record.evolution_type,
                    record.trigger,
                    record.baseline_id,
                    record.candidate_id,
                    record.failure_focus,
                    record.mutation_diff,
                    record.eval_score,
                    record.gate_decision,
                    record.created_version_id,
                    record.timestamp or utc_now_iso(),
                ),
            )
        return record.evolution_id

    def get_evolution_history(
        self, skill_name: str, limit: int = 20,
    ) -> list[dict[str, Any]]:
        """回溯 skill 的 evolution 历史。按 timestamp 降序。"""
        from psycopg.rows import dict_row

        with self._pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                rows = cur.execute(
                    """
                    SELECT * FROM skill_evolutions
                    WHERE skill_name = %s
                    ORDER BY timestamp DESC LIMIT %s
                    """,
                    (skill_name, limit),
                ).fetchall()
        return [dict(r) for r in rows]

    # ── eval 持久化（Layer 3 写，本层持久化）──

    def save_judgment(self, judgment: "EvalSkillJudgment") -> str:
        """写 skill_eval_judgments 表（upsert）。"""
        with self._pool.connection() as conn, conn.transaction():
            conn.execute(
                """
                INSERT INTO skill_eval_judgments
                    (judgment_id, skill_id, skill_name, task_id,
                     skill_applied, deviation_note, timestamp)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (judgment_id) DO UPDATE SET
                    skill_id = EXCLUDED.skill_id,
                    skill_name = EXCLUDED.skill_name,
                    task_id = EXCLUDED.task_id,
                    skill_applied = EXCLUDED.skill_applied,
                    deviation_note = EXCLUDED.deviation_note,
                    timestamp = EXCLUDED.timestamp
                """,
                (
                    judgment.judgment_id,
                    judgment.skill_id,
                    judgment.skill_name,
                    judgment.task_id,
                    1 if judgment.skill_applied else 0,
                    judgment.deviation_note,
                    judgment.timestamp or utc_now_iso(),
                ),
            )
        return judgment.judgment_id

    def get_judgments(
        self, skill_id: str, limit: int = 20,
    ) -> list["EvalSkillJudgment"]:
        """回溯 skill 的 SkillJudgment 历史。按 timestamp 降序。"""
        from psycopg.rows import dict_row

        from engram.backend.agents.skill.eval.types import SkillJudgment

        with self._pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                rows = cur.execute(
                    """
                    SELECT * FROM skill_eval_judgments
                    WHERE skill_id = %s
                    ORDER BY timestamp DESC LIMIT %s
                    """,
                    (skill_id, limit),
                ).fetchall()
        return [
            SkillJudgment(
                judgment_id=r["judgment_id"],
                skill_id=r["skill_id"],
                skill_name=r["skill_name"],
                task_id=r["task_id"],
                skill_applied=bool(r["skill_applied"]),
                deviation_note=r["deviation_note"],
                timestamp=r["timestamp"],
            )
            for r in rows
        ]

    def save_task_score(self, score: "TaskQualityScore") -> str:
        """写 task_quality_scores 表（upsert）。"""
        with self._pool.connection() as conn, conn.transaction():
            conn.execute(
                """
                INSERT INTO task_quality_scores
                    (score_id, task_id, task_completion, response_quality,
                     efficiency, tool_usage, overall_score, rationale, timestamp)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (score_id) DO UPDATE SET
                    task_id = EXCLUDED.task_id,
                    task_completion = EXCLUDED.task_completion,
                    response_quality = EXCLUDED.response_quality,
                    efficiency = EXCLUDED.efficiency,
                    tool_usage = EXCLUDED.tool_usage,
                    overall_score = EXCLUDED.overall_score,
                    rationale = EXCLUDED.rationale,
                    timestamp = EXCLUDED.timestamp
                """,
                (
                    score.score_id,
                    score.task_id,
                    score.task_completion,
                    score.response_quality,
                    score.efficiency,
                    score.tool_usage,
                    score.overall_score,
                    score.rationale,
                    score.timestamp or utc_now_iso(),
                ),
            )
        return score.score_id

    def get_task_scores(self, task_id: str) -> "TaskQualityScore | None":
        """查 task 的 TaskQualityScore。"""
        from psycopg.rows import dict_row

        from engram.backend.agents.skill.eval.types import TaskQualityScore

        with self._pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                row = cur.execute(
                    "SELECT * FROM task_quality_scores WHERE task_id = %s",
                    (task_id,),
                ).fetchone()
        if row is None:
            return None
        return TaskQualityScore(
            score_id=row["score_id"],
            task_id=row["task_id"],
            task_completion=row["task_completion"],
            response_quality=row["response_quality"],
            efficiency=row["efficiency"],
            tool_usage=row["tool_usage"],
            overall_score=row["overall_score"],
            rationale=row["rationale"],
            timestamp=row["timestamp"],
        )

    def save_eval_run(self, run: "EvalRun") -> str:
        """写 skill_eval_runs 表（upsert）。"""
        with self._pool.connection() as conn, conn.transaction():
            conn.execute(
                """
                INSERT INTO skill_eval_runs
                    (eval_run_id, eval_layer, skill_ids, candidate_id,
                     baseline_id, result_json, timestamp)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (eval_run_id) DO UPDATE SET
                    eval_layer = EXCLUDED.eval_layer,
                    skill_ids = EXCLUDED.skill_ids,
                    candidate_id = EXCLUDED.candidate_id,
                    baseline_id = EXCLUDED.baseline_id,
                    result_json = EXCLUDED.result_json,
                    timestamp = EXCLUDED.timestamp
                """,
                (
                    run.eval_run_id,
                    run.eval_layer,
                    json.dumps(list(run.skill_ids)),
                    run.candidate_id,
                    run.baseline_id,
                    run.result_json,
                    run.timestamp or utc_now_iso(),
                ),
            )
        return run.eval_run_id

    # ── helpers ──────────────────────────────────────────────

    def _row_to_record(self, conn: Any, row: dict[str, Any]) -> SkillRecord:
        parent_rows = conn.execute(
            "SELECT parent_skill_id FROM skill_lineage_parents WHERE skill_id = %s",
            (row["skill_id"],),
        ).fetchall()
        parents = tuple(r[0] for r in parent_rows)
        lineage = SkillLineage(
            parent_skill_ids=parents,
            generation=row["generation"],
            origin=row["origin"],
            version_hash=row["content_hash"],
            created_by=row["created_by"],
        )
        return SkillRecord(
            skill_id=row["skill_id"],
            name=row["name"],
            path=row["path"],
            content_hash=row["content_hash"],
            is_active=bool(row["is_active"]),
            lineage=lineage,
            description=row["description"],
            allowed_tools=tuple(json.loads(row["allowed_tools"])),
            enabled=bool(row["enabled"]),
            total_selections=row["total_selections"],
            total_applied=row["total_applied"],
            total_completions=row["total_completions"],
            total_fallbacks=row["total_fallbacks"],
            created_at=row["created_at"],
            last_updated=row["last_updated"],
        )

    def close(self) -> None:
        if self._owns_pool:
            self._pool.close()


class InMemorySkillStore:
    """轻量纯内存 SkillStore 实现（专供无 PostgreSQL 的纯逻辑单测注入）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: dict[str, SkillRecord] = {}
        self._parents: dict[str, list[str]] = {}
        self._judgments: list[dict[str, Any]] = []
        self._evolutions: dict[str, dict[str, Any]] = {}
        self._eval_judgments: dict[str, Any] = {}
        self._task_scores: dict[str, Any] = {}
        self._eval_runs: dict[str, Any] = {}

    def register(self, record: SkillRecord) -> str:
        now = utc_now_iso()
        with self._lock:
            if record.skill_id not in self._records:
                self._records[record.skill_id] = SkillRecord(
                    skill_id=record.skill_id,
                    name=record.name,
                    path=record.path,
                    content_hash=record.content_hash,
                    is_active=True,
                    lineage=SkillLineage(
                        parent_skill_ids=tuple(record.lineage.parent_skill_ids),
                        generation=record.lineage.generation,
                        origin=record.lineage.origin,
                        version_hash=record.content_hash,
                        created_by=record.lineage.created_by,
                    ),
                    description=record.description,
                    allowed_tools=tuple(record.allowed_tools),
                    enabled=record.enabled,
                    total_selections=0,
                    total_applied=0,
                    total_completions=0,
                    total_fallbacks=0,
                    created_at=now,
                    last_updated=now,
                )
            if record.lineage.parent_skill_ids:
                existing = self._parents.setdefault(record.skill_id, [])
                for pid in record.lineage.parent_skill_ids:
                    if pid not in existing:
                        existing.append(pid)
        return record.skill_id

    def discover(self, dirs: list[Path], origin: str = "IMPORTED") -> list[SkillRecord]:
        from engram.backend.agents.skill.parser import parse_skill_file

        results: list[SkillRecord] = []
        for d in dirs:
            for skill_md in Path(d).rglob("SKILL.md"):
                record = parse_skill_file(skill_md, origin=origin)
                self._upsert_record(record)
                results.append(record)
        return results

    def _upsert_record(self, record: SkillRecord) -> None:
        now = utc_now_iso()
        with self._lock:
            existing = self._records.get(record.skill_id)
            if existing is None:
                has_other_active = any(
                    r.name == record.name and r.is_active and r.skill_id != record.skill_id
                    for r in self._records.values()
                )
                self._records[record.skill_id] = SkillRecord(
                    skill_id=record.skill_id,
                    name=record.name,
                    path=record.path,
                    content_hash=record.content_hash,
                    is_active=not has_other_active,
                    lineage=SkillLineage(
                        parent_skill_ids=tuple(record.lineage.parent_skill_ids),
                        generation=record.lineage.generation,
                        origin=record.lineage.origin,
                        version_hash=record.content_hash,
                        created_by=record.lineage.created_by,
                    ),
                    description=record.description,
                    allowed_tools=tuple(record.allowed_tools),
                    enabled=record.enabled,
                    total_selections=0,
                    total_applied=0,
                    total_completions=0,
                    total_fallbacks=0,
                    created_at=now,
                    last_updated=now,
                )
            else:
                self._records[record.skill_id] = SkillRecord(
                    skill_id=existing.skill_id,
                    name=existing.name,
                    path=record.path,
                    content_hash=record.content_hash,
                    is_active=existing.is_active,
                    lineage=SkillLineage(
                        parent_skill_ids=tuple(self._parents.get(existing.skill_id, list(existing.lineage.parent_skill_ids))),
                        generation=existing.lineage.generation,
                        origin=existing.lineage.origin,
                        version_hash=record.content_hash,
                        created_by=existing.lineage.created_by,
                    ),
                    description=record.description,
                    allowed_tools=tuple(record.allowed_tools),
                    enabled=existing.enabled,
                    total_selections=existing.total_selections,
                    total_applied=existing.total_applied,
                    total_completions=existing.total_completions,
                    total_fallbacks=existing.total_fallbacks,
                    created_at=existing.created_at,
                    last_updated=now,
                )
            if record.lineage.parent_skill_ids:
                plist = self._parents.setdefault(record.skill_id, [])
                for pid in record.lineage.parent_skill_ids:
                    if pid not in plist:
                        plist.append(pid)

    def _hydrate(self, rec: SkillRecord) -> SkillRecord:
        parents = tuple(self._parents.get(rec.skill_id, list(rec.lineage.parent_skill_ids)))
        return SkillRecord(
            skill_id=rec.skill_id,
            name=rec.name,
            path=rec.path,
            content_hash=rec.content_hash,
            is_active=rec.is_active,
            lineage=SkillLineage(
                parent_skill_ids=parents,
                generation=rec.lineage.generation,
                origin=rec.lineage.origin,
                version_hash=rec.content_hash,
                created_by=rec.lineage.created_by,
            ),
            description=rec.description,
            allowed_tools=rec.allowed_tools,
            enabled=rec.enabled,
            total_selections=rec.total_selections,
            total_applied=rec.total_applied,
            total_completions=rec.total_completions,
            total_fallbacks=rec.total_fallbacks,
            created_at=rec.created_at,
            last_updated=rec.last_updated,
        )

    def get(self, skill_id: str) -> SkillRecord | None:
        with self._lock:
            rec = self._records.get(skill_id)
            return self._hydrate(rec) if rec is not None else None

    def get_active(self, name: str) -> SkillRecord | None:
        with self._lock:
            for rec in self._records.values():
                if rec.name == name and rec.is_active:
                    return self._hydrate(rec)
            return None

    def list_active(self) -> list[SkillRecord]:
        with self._lock:
            return [self._hydrate(r) for r in self._records.values() if r.is_active]

    def set_enabled(self, skill_id: str, enabled: bool) -> bool:
        with self._lock:
            rec = self._records.get(skill_id)
            if rec is None:
                return False
            self._records[skill_id] = SkillRecord(
                skill_id=rec.skill_id,
                name=rec.name,
                path=rec.path,
                content_hash=rec.content_hash,
                is_active=rec.is_active,
                lineage=rec.lineage,
                description=rec.description,
                allowed_tools=rec.allowed_tools,
                enabled=enabled,
                total_selections=rec.total_selections,
                total_applied=rec.total_applied,
                total_completions=rec.total_completions,
                total_fallbacks=rec.total_fallbacks,
                created_at=rec.created_at,
                last_updated=rec.last_updated,
            )
            return True

    def create_version(self, parent_id: str, record: SkillRecord, origin: str) -> str:
        now = utc_now_iso()
        with self._lock:
            if record.skill_id in self._records:
                raise ValueError(f"skill_id already exists: {record.skill_id}")
            for sid, existing in list(self._records.items()):
                if existing.name == record.name and existing.is_active:
                    self._records[sid] = SkillRecord(
                        skill_id=existing.skill_id,
                        name=existing.name,
                        path=existing.path,
                        content_hash=existing.content_hash,
                        is_active=False,
                        lineage=existing.lineage,
                        description=existing.description,
                        allowed_tools=existing.allowed_tools,
                        enabled=existing.enabled,
                        total_selections=existing.total_selections,
                        total_applied=existing.total_applied,
                        total_completions=existing.total_completions,
                        total_fallbacks=existing.total_fallbacks,
                        created_at=existing.created_at,
                        last_updated=existing.last_updated,
                    )
            self._parents[record.skill_id] = [parent_id]
            self._records[record.skill_id] = SkillRecord(
                skill_id=record.skill_id,
                name=record.name,
                path=record.path,
                content_hash=record.content_hash,
                is_active=True,
                lineage=SkillLineage(
                    parent_skill_ids=(parent_id,),
                    generation=record.lineage.generation,
                    origin=origin,
                    version_hash=record.content_hash,
                    created_by=record.lineage.created_by,
                ),
                description=record.description,
                allowed_tools=tuple(record.allowed_tools),
                enabled=record.enabled,
                total_selections=0,
                total_applied=0,
                total_completions=0,
                total_fallbacks=0,
                created_at=now,
                last_updated=now,
            )
        return record.skill_id

    def get_versions(self, name: str) -> list[SkillRecord]:
        with self._lock:
            matched = [self._hydrate(r) for r in self._records.values() if r.name == name]
        matched.sort(key=lambda r: r.lineage.generation)
        return matched

    def rollback(self, skill_id: str) -> None:
        with self._lock:
            target = self._records.get(skill_id)
            if target is None:
                return
            for sid, rec in list(self._records.items()):
                if rec.name == target.name:
                    self._records[sid] = SkillRecord(
                        skill_id=rec.skill_id,
                        name=rec.name,
                        path=rec.path,
                        content_hash=rec.content_hash,
                        is_active=(sid == skill_id),
                        lineage=rec.lineage,
                        description=rec.description,
                        allowed_tools=rec.allowed_tools,
                        enabled=rec.enabled,
                        total_selections=rec.total_selections,
                        total_applied=rec.total_applied,
                        total_completions=rec.total_completions,
                        total_fallbacks=rec.total_fallbacks,
                        created_at=rec.created_at,
                        last_updated=rec.last_updated,
                    )

    def record_selection(self, skill_id: str) -> None:
        now = utc_now_iso()
        with self._lock:
            rec = self._records.get(skill_id)
            if rec is None:
                return
            self._records[skill_id] = SkillRecord(
                skill_id=rec.skill_id,
                name=rec.name,
                path=rec.path,
                content_hash=rec.content_hash,
                is_active=rec.is_active,
                lineage=rec.lineage,
                description=rec.description,
                allowed_tools=rec.allowed_tools,
                enabled=rec.enabled,
                total_selections=rec.total_selections + 1,
                total_applied=rec.total_applied,
                total_completions=rec.total_completions,
                total_fallbacks=rec.total_fallbacks,
                created_at=rec.created_at,
                last_updated=now,
            )

    def record_outcome(
        self,
        skill_id: str,
        run_id: str,
        applied: bool | None,
        task_completed: bool,
        note: str = "",
    ) -> None:
        now = utc_now_iso()
        with self._lock:
            rec = self._records.get(skill_id)
            if rec is None:
                return
            inc_applied = 1 if applied is True else 0
            inc_completion = 1 if (applied is True and task_completed) else 0
            inc_fallback = 1 if (applied is False and not task_completed) else 0
            self._records[skill_id] = SkillRecord(
                skill_id=rec.skill_id,
                name=rec.name,
                path=rec.path,
                content_hash=rec.content_hash,
                is_active=rec.is_active,
                lineage=rec.lineage,
                description=rec.description,
                allowed_tools=rec.allowed_tools,
                enabled=rec.enabled,
                total_selections=rec.total_selections,
                total_applied=rec.total_applied + inc_applied,
                total_completions=rec.total_completions + inc_completion,
                total_fallbacks=rec.total_fallbacks + inc_fallback,
                created_at=rec.created_at,
                last_updated=now,
            )
            self._judgments.append({
                "run_id": run_id,
                "skill_id": skill_id,
                "applied": applied,
                "task_completed": task_completed,
                "ts": now,
                "note": note,
            })

    def get_metrics(self, skill_id: str) -> SkillMetrics | None:
        with self._lock:
            rec = self._records.get(skill_id)
            if rec is None:
                return None
            sel = rec.total_selections
            app = rec.total_applied
            comp = rec.total_completions
            fb = rec.total_fallbacks
            return SkillMetrics(
                skill_id=skill_id,
                selections=sel,
                applied=app,
                completions=comp,
                fallbacks=fb,
                applied_rate=app / sel if sel else 0.0,
                completion_rate=comp / app if app else 0.0,
                effective_rate=comp / sel if sel else 0.0,
                fallback_rate=fb / sel if sel else 0.0,
            )

    def get_top_skills(
        self,
        n: int,
        metric: str = "effective_rate",
        min_selections: int = 5,
    ) -> list[SkillRecord]:
        with self._lock:
            records = [
                self._hydrate(r)
                for r in self._records.values()
                if r.is_active and r.total_selections >= min_selections
            ]
        records.sort(key=lambda r: getattr(r, metric), reverse=True)
        return records[:n]

    def health_check(
        self,
        threshold: float = 0.4,
        min_selections: int = 5,
    ) -> list[SkillHealth]:
        return [
            SkillHealth(
                skill_id=rec.skill_id,
                name=rec.name,
                effective_rate=rec.effective_rate,
                fallback_rate=rec.fallback_rate,
                total_selections=rec.total_selections,
                degraded=(
                    rec.total_selections >= min_selections
                    and rec.effective_rate < threshold
                ),
            )
            for rec in self.list_active()
        ]

    def record_evolution(self, record: "EvolutionRecord") -> str:
        with self._lock:
            self._evolutions[record.evolution_id] = {
                "evolution_id": record.evolution_id,
                "skill_name": record.skill_name,
                "evolution_type": record.evolution_type,
                "trigger": record.trigger,
                "baseline_id": record.baseline_id,
                "candidate_id": record.candidate_id,
                "failure_focus": record.failure_focus,
                "mutation_diff": record.mutation_diff,
                "eval_score": record.eval_score,
                "gate_decision": record.gate_decision,
                "created_version_id": record.created_version_id,
                "timestamp": record.timestamp or utc_now_iso(),
            }
        return record.evolution_id

    def get_evolution_history(
        self, skill_name: str, limit: int = 20,
    ) -> list[dict[str, Any]]:
        with self._lock:
            matched = [
                dict(r)
                for r in self._evolutions.values()
                if r["skill_name"] == skill_name
            ]
        matched.sort(key=lambda r: r.get("timestamp", ""), reverse=True)
        return matched[:limit]

    def save_judgment(self, judgment: "EvalSkillJudgment") -> str:
        with self._lock:
            self._eval_judgments[judgment.judgment_id] = judgment
        return judgment.judgment_id

    def get_judgments(
        self, skill_id: str, limit: int = 20,
    ) -> list["EvalSkillJudgment"]:
        with self._lock:
            matched = [
                j for j in self._eval_judgments.values()
                if j.skill_id == skill_id
            ]
        matched.sort(key=lambda j: j.timestamp or "", reverse=True)
        return matched[:limit]

    def save_task_score(self, score: "TaskQualityScore") -> str:
        with self._lock:
            self._task_scores[score.score_id] = score
        return score.score_id

    def get_task_scores(self, task_id: str) -> "TaskQualityScore | None":
        with self._lock:
            for score in self._task_scores.values():
                if score.task_id == task_id:
                    return score
            return None

    def save_eval_run(self, run: "EvalRun") -> str:
        with self._lock:
            self._eval_runs[run.eval_run_id] = run
        return run.eval_run_id

    def close(self) -> None:
        return None
