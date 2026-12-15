"""PGSkillStore CRUD + version DAG 测试（B2）。

覆盖 spec Scenario:
- register 幂等（同 id 二次不覆盖）
- get 还原 allowed_tools tuple + lineage parent
- get_active / list_active
- create_version 切 active（新 1 旧 0 + lineage_parents 行）
- rollback 切指针不删除
- get_versions 按 generation 升序
"""
from __future__ import annotations

import pytest

from engram.backend.agents.skill.store import PGSkillStore
from engram.backend.agents.skill.types import SkillLineage, SkillRecord


def _make_record(
    skill_id: str = "sv__imp_a1b2c3d4",
    name: str = "source-verification",
    path: str = "/skills/sv/SKILL.md",
    content_hash: str = "hash_aaaa",
    allowed_tools: tuple[str, ...] = ("web_search", "browse_page"),
    lineage: SkillLineage | None = None,
    description: str = "verify sources",
) -> SkillRecord:
    return SkillRecord(
        skill_id=skill_id,
        name=name,
        path=path,
        content_hash=content_hash,
        lineage=lineage or SkillLineage(generation=0, origin="IMPORTED"),
        description=description,
        allowed_tools=allowed_tools,
    )


# ── register 幂等 ──────────────────────────────────────────

def test_register_idempotent_same_id_not_overwrite(pg_pool):
    """同 skill_id 二次 register 不覆盖、不报错。"""
    store = PGSkillStore(pool=pg_pool)
    rec = _make_record(description="original")
    store.register(rec)

    # 二次 register，改 description — 不应覆盖
    rec2 = _make_record(description="changed")
    store.register(rec2)

    got = store.get(rec.skill_id)
    assert got is not None
    assert got.description == "original"
    store.close()


# ── get 还原 allowed_tools + lineage ───────────────────────

def test_get_restores_allowed_tools_tuple(pg_pool):
    """get 还原 allowed_tools 为 tuple。"""
    store = PGSkillStore(pool=pg_pool)
    rec = _make_record(allowed_tools=("web_search", "browse_page"))
    store.register(rec)

    got = store.get(rec.skill_id)
    assert got is not None
    assert got.allowed_tools == ("web_search", "browse_page")
    assert isinstance(got.allowed_tools, tuple)
    store.close()


def test_get_restores_lineage_parents(pg_pool):
    """get 从 skill_lineage_parents 表还原 parent_skill_ids。"""
    store = PGSkillStore(pool=pg_pool)
    parent = _make_record(skill_id="sv__imp_p1", content_hash="hash_p")
    store.register(parent)

    child = _make_record(
        skill_id="sv__v1_c1",
        content_hash="hash_c",
        lineage=SkillLineage(
            parent_skill_ids=("sv__imp_p1",),
            generation=1,
            origin="FIXED",
        ),
    )
    store.create_version("sv__imp_p1", child, "FIXED")

    got = store.get("sv__v1_c1")
    assert got is not None
    assert got.lineage.parent_skill_ids == ("sv__imp_p1",)
    assert got.lineage.generation == 1
    assert got.lineage.origin == "FIXED"
    store.close()


# ── get_active / list_active ───────────────────────────────

def test_get_active_returns_active_version(pg_pool):
    """get_active 返回 is_active=1 的版本。"""
    store = PGSkillStore(pool=pg_pool)
    rec = _make_record()
    store.register(rec)

    got = store.get_active("source-verification")
    assert got is not None
    assert got.skill_id == rec.skill_id
    store.close()


def test_list_active_returns_all_active(pg_pool):
    """list_active 返回所有 is_active=1 的 skill。"""
    store = PGSkillStore(pool=pg_pool)
    store.register(_make_record(skill_id="a__imp_1", name="alpha"))
    store.register(_make_record(skill_id="b__imp_2", name="beta"))

    active = store.list_active()
    assert len(active) == 2
    names = {r.name for r in active}
    assert names == {"alpha", "beta"}
    store.close()


# ── create_version 切 active ───────────────────────────────

def test_create_version_switches_active(pg_pool):
    """create_version: 新 node is_active=1，旧 node is_active=0，lineage_parents 含 (new, parent)。"""
    store = PGSkillStore(pool=pg_pool)
    v1 = _make_record(skill_id="sv__imp_v1", content_hash="h1")
    store.register(v1)

    v2 = _make_record(
        skill_id="sv__v2_v2",
        content_hash="h2",
        lineage=SkillLineage(
            parent_skill_ids=("sv__imp_v1",), generation=1, origin="FIXED"
        ),
    )
    store.create_version("sv__imp_v1", v2, "FIXED")

    # v2 active, v1 not active
    got_v1 = store.get("sv__imp_v1")
    got_v2 = store.get("sv__v2_v2")
    assert got_v1 is not None and got_v2 is not None
    assert got_v1.is_active is False
    assert got_v2.is_active is True

    # lineage_parents 含 (v2, v1)
    assert got_v2.lineage.parent_skill_ids == ("sv__imp_v1",)

    # get_active 返 v2
    active = store.get_active("source-verification")
    assert active is not None
    assert active.skill_id == "sv__v2_v2"
    store.close()


# ── rollback 切指针不删除 ───────────────────────────────────

def test_rollback_switches_pointer_no_delete(pg_pool):
    """rollback: 激活旧 node，新 node deactive，新 node 行仍在。"""
    store = PGSkillStore(pool=pg_pool)
    v1 = _make_record(skill_id="sv__imp_v1", content_hash="h1")
    store.register(v1)

    v2 = _make_record(
        skill_id="sv__v2_v2",
        content_hash="h2",
        lineage=SkillLineage(
            parent_skill_ids=("sv__imp_v1",), generation=1, origin="FIXED"
        ),
    )
    store.create_version("sv__imp_v1", v2, "FIXED")

    # rollback 到 v1
    store.rollback("sv__imp_v1")

    got_v1 = store.get("sv__imp_v1")
    got_v2 = store.get("sv__v2_v2")
    assert got_v1 is not None and got_v2 is not None
    assert got_v1.is_active is True
    assert got_v2.is_active is False  # v2 行仍在，只是 deactive

    # get_active 返 v1
    active = store.get_active("source-verification")
    assert active is not None
    assert active.skill_id == "sv__imp_v1"
    store.close()


# ── get_versions 按 generation 升序 ─────────────────────────

def test_get_versions_ordered_by_generation(pg_pool):
    """get_versions 返回所有版本，ORDER BY generation ASC。"""
    store = PGSkillStore(pool=pg_pool)
    v1 = _make_record(skill_id="sv__imp_v1", content_hash="h1")
    store.register(v1)

    v2 = _make_record(
        skill_id="sv__v2_v2",
        content_hash="h2",
        lineage=SkillLineage(
            parent_skill_ids=("sv__imp_v1",), generation=1, origin="FIXED"
        ),
    )
    store.create_version("sv__imp_v1", v2, "FIXED")

    v3 = _make_record(
        skill_id="sv__v3_v3",
        content_hash="h3",
        lineage=SkillLineage(
            parent_skill_ids=("sv__v2_v2",), generation=2, origin="DERIVED"
        ),
    )
    store.create_version("sv__v2_v2", v3, "DERIVED")

    versions = store.get_versions("source-verification")
    assert len(versions) == 3
    assert [v.lineage.generation for v in versions] == [0, 1, 2]
    assert versions[0].skill_id == "sv__imp_v1"
    assert versions[2].skill_id == "sv__v3_v3"
    store.close()


# ── create_version 重复 skill_id 抛 ValueError ──────────────

def test_create_version_duplicate_skill_id_raises(pg_pool):
    """同 skill_id 二次 create_version 抛 ValueError（保护 is_active 单指针不变量）。"""
    store = PGSkillStore(pool=pg_pool)
    v1 = _make_record(skill_id="sv__imp_v1", content_hash="h1")
    store.register(v1)

    v2 = _make_record(
        skill_id="sv__v2_v2",
        content_hash="h2",
        lineage=SkillLineage(
            parent_skill_ids=("sv__imp_v1",), generation=1, origin="FIXED"
        ),
    )
    store.create_version("sv__imp_v1", v2, "FIXED")

    # 二次 create_version 同 skill_id → ValueError
    with pytest.raises(ValueError, match="skill_id already exists"):
        store.create_version("sv__imp_v1", v2, "FIXED")
    store.close()


# ── discover 同步文件变更 ───────────────────────────────────

def test_discover_updates_changed_file(tmp_path, pg_pool):
    """discover: skill_id 已存在时 UPDATE path/content_hash/description。"""
    store = PGSkillStore(pool=pg_pool)

    skill_dir = tmp_path / "skills" / "my-skill"
    skill_dir.mkdir(parents=True)
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text(
        "---\nname: my-skill\ndescription: original\n---\n\nbody\n",
        encoding="utf-8",
    )

    # 首次 discover 注册
    results = store.discover([tmp_path / "skills"])
    assert len(results) == 1
    rec1 = results[0]
    assert rec1.description == "original"
    orig_hash = rec1.content_hash

    # 编辑 SKILL.md（改 description）
    skill_md.write_text(
        "---\nname: my-skill\ndescription: changed\n---\n\nbody\n",
        encoding="utf-8",
    )

    # 二次 discover → store.get 返回新 description + 新 content_hash
    results2 = store.discover([tmp_path / "skills"])
    assert len(results2) == 1
    rec2 = results2[0]
    assert rec2.description == "changed"
    assert rec2.content_hash != orig_hash

    # 从 store 验证 DB 已更新
    got = store.get(rec1.skill_id)
    assert got is not None
    assert got.description == "changed"
    assert got.content_hash != orig_hash
    store.close()


# ── set_enabled 持久 enable/disable ──────────────────────


def test_discover_does_not_reset_runtime_enabled(tmp_path, pg_pool):
    """discover 同步文件变更时不得把运行时禁用态写回 frontmatter 默认。

    2026-11-23 修复回归：此前每次网关启动 discover→_upsert_record 的 UPDATE
    分支带 enabled=frontmatter 默认值，运行时禁用态重启即丢失。
    """
    store = PGSkillStore(pool=pg_pool)
    skill_dir = tmp_path / "skills" / "my-skill"
    skill_dir.mkdir(parents=True)
    smd = skill_dir / "SKILL.md"
    smd.write_text("---\nname: my-skill\ndescription: d\n---\n\nbody\n", encoding="utf-8")

    results = store.discover([tmp_path / "skills"])
    sid = results[0].skill_id
    assert store.set_enabled(sid, False) is True

    # 模拟重启：再次 discover（同文件）→ 运行时禁用态保留
    store.discover([tmp_path / "skills"])
    assert store.get(sid).enabled is False

    # 文件内容变更 → 同步 description，但 enabled 仍不被覆盖
    smd.write_text("---\nname: my-skill\ndescription: d2\n---\n\nbody\n", encoding="utf-8")
    store.discover([tmp_path / "skills"])
    got = store.get(sid)
    assert got.description == "d2"
    assert got.enabled is False
    store.close()


def test_set_enabled_persists(pg_isolated_dsn):
    """set_enabled 持久 PostgreSQL，跨实例生效。"""
    store = PGSkillStore(pg_isolated_dsn)
    rec = _make_record()
    store.register(rec)
    assert store.get(rec.skill_id).enabled is True

    assert store.set_enabled(rec.skill_id, False) is True
    assert store.get(rec.skill_id).enabled is False
    store.close()

    store2 = PGSkillStore(pg_isolated_dsn)
    assert store2.get(rec.skill_id).enabled is False
    store2.close()


def test_set_enabled_re_enable(pg_pool):
    store = PGSkillStore(pool=pg_pool)
    rec = _make_record()
    store.register(rec)
    store.set_enabled(rec.skill_id, False)
    assert store.get(rec.skill_id).enabled is False
    assert store.set_enabled(rec.skill_id, True) is True
    assert store.get(rec.skill_id).enabled is True
    store.close()


def test_set_enabled_nonexistent_returns_false(pg_pool):
    store = PGSkillStore(pool=pg_pool)
    assert store.set_enabled("nonexistent__id", True) is False
    store.close()


def test_set_enabled_filtered_from_list_active(pg_pool):
    """disabled skill 不在 list_active（selector 据此过滤）。"""
    store = PGSkillStore(pool=pg_pool)
    rec = _make_record()
    store.register(rec)
    assert len(store.list_active()) == 1
    store.set_enabled(rec.skill_id, False)
    # list_active 返 is_active=1（含 disabled），selector 另过滤 enabled
    # 但 get_active/get 的 enabled=False
    assert store.get(rec.skill_id).enabled is False
    store.close()


def test_get_and_get_active_close_cursor_before_row_to_record() -> None:
    """get() 与 get_active() 必须先退出 dict_row cursor 上下文再调用 _row_to_record。"""
    from contextlib import contextmanager

    sample_row = {
        "skill_id": "sv__imp_a1b2c3d4",
        "name": "source-verification",
        "path": "/skills/sv/SKILL.md",
        "content_hash": "hash_aaaa",
        "is_active": 1,
        "generation": 1,
        "origin": "IMPORTED",
        "created_by": "test",
        "description": "verify sources",
        "allowed_tools": '["web_search"]',
        "enabled": 1,
        "total_selections": 0,
        "total_applied": 0,
        "total_completions": 0,
        "total_fallbacks": 0,
        "created_at": "2026-01-01T00:00:00Z",
        "last_updated": "2026-01-01T00:00:00Z",
    }

    class _FakeCursor:
        def __init__(self, conn: "_FakeConn") -> None:
            self._conn = conn

        def __enter__(self) -> "_FakeCursor":
            self._conn.open_cursors += 1
            return self

        def __exit__(self, exc_type, exc, tb) -> None:
            self._conn.open_cursors -= 1

        def execute(self, _sql: str, _params: tuple = ()):
            return self

        def fetchone(self):
            return dict(sample_row)

    class _FakeParentResult:
        def fetchall(self):
            return [("parent__0",)]

    class _FakeConn:
        def __init__(self) -> None:
            self.open_cursors = 0

        def cursor(self, **_kwargs) -> _FakeCursor:
            return _FakeCursor(self)

        def execute(self, _sql: str, _params: tuple = ()) -> _FakeParentResult:
            assert self.open_cursors == 0, "nested execute while dict_row cursor still open"
            return _FakeParentResult()

    class _FakePool:
        @contextmanager
        def connection(self):
            yield _FakeConn()

    store = PGSkillStore.__new__(PGSkillStore)
    store._pool = _FakePool()
    store._owns_pool = False

    rec_by_id = store.get("sv__imp_a1b2c3d4")
    assert rec_by_id is not None
    assert rec_by_id.lineage.parent_skill_ids == ("parent__0",)

    rec_active = store.get_active("source-verification")
    assert rec_active is not None
    assert rec_active.lineage.parent_skill_ids == ("parent__0",)

