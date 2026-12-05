"""traces.md <-> PG cold tier migration, verification, and rollback export (issue 07 + Phase 3C).

支持双向迁移与安全校验闭环：
- 迁移前自动快照备份 `traces.md.bak`（可用 `--no-backup` 显式关闭）
- 幂等导入 `traces.md -> Postgres`（已存在 `trace_id` 跳过；`--dry-run` 只报数量）
- 迁移后一致性校验（`verify_migration` / `--verify`）：比对源 Markdown 与 PG 的
  数量及 `trace_id` 集合，校验不一致返回非零退出码
- 回滚导出（`export_pg_to_markdown` / `--rollback-export`）：从 PG 冷层原子导出
  为 `MarkdownFileStore` 可无损读回的 `traces.md` 格式

用法（命令行，仓库根）：
    python -m engram.backend.agents.memory.adapters.migration \
        --dsn postgresql://engram:engram@localhost:5432/engram \
        [--traces .engram/memory] [--dry-run] [--verify]

    python -m engram.backend.agents.memory.adapters.migration \
        --dsn postgresql://engram:engram@localhost:5432/engram \
        --rollback-export .engram/memory-rollback [--overwrite]
"""

from __future__ import annotations

import argparse
import logging
import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from engram.backend.agents.memory.adapters.pg_store import PostgresMemoryStore
from engram.backend.agents.memory.exceptions import MemoryConflictError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MigrationVerificationReport:
    """源 Markdown 与 PG 冷层的迁移一致性校验报告。"""

    source_count: int
    target_count: int
    matched_count: int
    missing_in_pg: tuple[str, ...]
    extra_in_pg: tuple[str, ...]
    exact_match: bool
    ok: bool


def _resolve_storage_dir(storage_path: str | Path) -> Path:
    """将目录或 traces.md 文件路径统一规范为存储根目录。"""
    p = Path(storage_path)
    if p.name == "traces.md" and (p.is_file() or not p.exists()):
        return p.parent
    return p


def _resolve_traces_file(storage_path: str | Path) -> Path:
    p = Path(storage_path)
    if p.name == "traces.md" and (p.is_file() or not p.exists()):
        return p
    return p / "traces.md"


def backup_markdown_traces(storage_path: str | Path) -> Path | None:
    """迁移/覆盖前生成 `traces.md.bak` 快照备份。源文件不存在时返回 None。"""
    traces_file = _resolve_traces_file(storage_path)
    if not traces_file.exists():
        return None
    backup_path = traces_file.with_name(f"{traces_file.name}.bak")
    shutil.copy2(traces_file, backup_path)
    logger.info("created markdown traces backup at %s", backup_path)
    return backup_path


def load_markdown_traces(storage_path: str) -> list:
    """用 MarkdownFileStore 的既有解析路径读全部存量 trace（只读，不落盘）。"""
    from engram.backend.agents.memory.strategies.default.store import MarkdownFileStore

    storage_dir = _resolve_storage_dir(storage_path)
    store = MarkdownFileStore(storage_dir)  # 构造即解析 traces.md 建索引
    return store.list_all()


def verify_migration(
    storage_path: str,
    dsn: str,
    *,
    allow_extra_in_pg: bool = False,
) -> MigrationVerificationReport:
    """比对源 Markdown 与 PG 冷层的 trace 数量与 `trace_id` 集合。"""
    source_traces = load_markdown_traces(storage_path)
    source_ids = {t.id for t in source_traces}

    cold = PostgresMemoryStore(dsn)
    try:
        target_traces = cold.list_all()
    finally:
        cold.close()
    target_ids = {t.id for t in target_traces}

    missing = tuple(sorted(source_ids - target_ids))
    extra = tuple(sorted(target_ids - source_ids))
    matched = len(source_ids & target_ids)
    exact_match = (
        len(source_ids) == len(target_ids)
        and not missing
        and not extra
    )
    ok = (not missing and matched == len(source_ids)) if allow_extra_in_pg else exact_match
    return MigrationVerificationReport(
        source_count=len(source_ids),
        target_count=len(target_ids),
        matched_count=matched,
        missing_in_pg=missing,
        extra_in_pg=extra,
        exact_match=exact_match,
        ok=ok,
    )


def migrate_markdown_to_pg(
    storage_path: str,
    dsn: str,
    *,
    dry_run: bool = False,
    backup: bool = True,
    verify: bool = False,
    allow_extra_in_pg: bool = False,
) -> tuple[int, int]:
    """迁移 traces.md 存量到冷层。返回 (migrated, skipped)。

    - 幂等：trace_id 已在冷层 → 跳过计数（重跑不重复导入）。
    - backup=True（默认，非 dry_run）：写入前自动生成 `traces.md.bak` 快照。
    - verify=True（非 dry_run）：导入后校验源与 PG 的 trace_id 集合，不一致抛 RuntimeError。
    """
    traces = load_markdown_traces(storage_path)
    migrated = 0
    skipped = 0
    if dry_run:
        return 0, len(traces)

    if backup:
        backup_markdown_traces(storage_path)

    cold = PostgresMemoryStore(dsn)
    try:
        for trace in traces:
            try:
                cold.add(trace)
                migrated += 1
            except MemoryConflictError:
                skipped += 1
    finally:
        cold.close()

    if verify:
        report = verify_migration(
            storage_path, dsn, allow_extra_in_pg=allow_extra_in_pg
        )
        if not report.ok:
            raise RuntimeError(
                "migration verification failed: "
                f"source={report.source_count}, target={report.target_count}, "
                f"missing={list(report.missing_in_pg)}, extra={list(report.extra_in_pg)}"
            )

    return migrated, skipped


def export_pg_to_markdown(
    dsn: str,
    target_storage_path: str,
    *,
    overwrite: bool = False,
    user_id: str | None = None,
    thread_id: str | None = None,
) -> int:
    """从 Postgres 冷层导出记忆回 Markdown 存储格式（可回滚路径）。

    导出文件使用 `MarkdownFileStore` 相同的序列化格式并经临时文件原子替换，
    保证 `MarkdownFileStore(target_storage_path)` 可无损读回全部字段。
    返回导出的 trace 数量。
    """
    from engram.backend.agents.memory.strategies.default.store import MarkdownFileStore

    cold = PostgresMemoryStore(dsn)
    try:
        all_traces = cold.list_all()
        if user_id is not None:
            allowed_ids = set(cold.list_partition(user_id, thread_id))
            traces = [t for t in all_traces if t.id in allowed_ids]
        else:
            traces = all_traces
    finally:
        cold.close()

    target_dir = _resolve_storage_dir(target_storage_path)
    target_dir.mkdir(parents=True, exist_ok=True)
    traces_file = target_dir / "traces.md"

    if traces_file.exists():
        if not overwrite:
            raise FileExistsError(
                f"target traces file already exists: {traces_file} (pass overwrite=True to replace)"
            )
        backup_markdown_traces(target_dir)

    # Reuse MarkdownFileStore's exact serializer without mutating target before atomic swap.
    import tempfile

    serializer = MarkdownFileStore.__new__(MarkdownFileStore)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target_dir,
            prefix="traces.md.",
            suffix=".tmp",
            delete=False,
        ) as f:
            tmp_path = Path(f.name)
            f.write("# Memory Traces\n\n")
            for trace in traces:
                body = serializer._serialize_trace(trace)
                f.write(f"<!-- trace: {trace.id} -->\n{body}\n\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, traces_file)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise

    logger.info("exported %d traces from PG cold tier to %s", len(traces), traces_file)
    return len(traces)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Migrate traces.md into the PG cold tier, verify, or rollback-export"
    )
    parser.add_argument("--dsn", required=True, help="Postgres DSN of the cold tier")
    parser.add_argument("--traces", default=".engram/memory", help="Markdown storage root")
    parser.add_argument("--dry-run", action="store_true", help="count only, write nothing")
    parser.add_argument(
        "--no-backup",
        action="store_true",
        help="skip automatic traces.md.bak snapshot before migration",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="verify source Markdown and PG cold tier trace counts and trace_id sets",
    )
    parser.add_argument(
        "--allow-extra",
        action="store_true",
        help="during --verify, allow additional trace_ids in PG beyond source Markdown",
    )
    parser.add_argument(
        "--rollback-export",
        metavar="TARGET_DIR",
        default=None,
        help="export traces from PG cold tier back into a MarkdownFileStore directory",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="allow replacing an existing traces.md during --rollback-export",
    )
    args = parser.parse_args(argv)

    if args.rollback_export:
        exported = export_pg_to_markdown(
            args.dsn,
            args.rollback_export,
            overwrite=args.overwrite,
        )
        print(
            f"[migration] rollback-export: exported {exported} traces to {args.rollback_export}"
        )
        return 0

    if args.dry_run:
        _, count = migrate_markdown_to_pg(args.traces, args.dsn, dry_run=True)
        print(f"[migration] dry-run: {count} traces would migrate from {args.traces}")
        if args.verify:
            report = verify_migration(
                args.traces, args.dsn, allow_extra_in_pg=args.allow_extra
            )
            print(
                f"[migration] verify: ok={report.ok} source={report.source_count} "
                f"target={report.target_count} matched={report.matched_count} "
                f"missing={len(report.missing_in_pg)} extra={len(report.extra_in_pg)}"
            )
            return 0 if report.ok else 1
        return 0

    migrated, skipped = migrate_markdown_to_pg(
        args.traces,
        args.dsn,
        dry_run=False,
        backup=not args.no_backup,
        verify=False,
    )
    print(f"[migration] migrated {migrated}, skipped (already present) {skipped}")

    if args.verify:
        report = verify_migration(
            args.traces, args.dsn, allow_extra_in_pg=args.allow_extra
        )
        print(
            f"[migration] verify: ok={report.ok} source={report.source_count} "
            f"target={report.target_count} matched={report.matched_count} "
            f"missing={len(report.missing_in_pg)} extra={len(report.extra_in_pg)}"
        )
        return 0 if report.ok else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
