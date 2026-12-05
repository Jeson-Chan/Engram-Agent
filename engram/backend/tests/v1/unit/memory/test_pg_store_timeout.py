from __future__ import annotations

import time
from unittest.mock import MagicMock, patch

import pytest

from engram.backend.agents.memory.adapters.pg_store import PostgresMemoryStore


def test_pg_store_default_timeout_and_closes_pool_on_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """PostgresMemoryStore 默认 3s 超时并在建连失败时清理连接池。"""
    monkeypatch.delenv("ENGRAM_MEMORY_CONNECT_TIMEOUT", raising=False)
    fake_pool = MagicMock()
    fake_pool.connection.side_effect = TimeoutError("pool timeout")

    captured: dict = {}

    def _fake_pool_cls(**kwargs):
        captured.update(kwargs)
        return fake_pool

    with patch("engram.backend.agents.memory.adapters.pg_store.ConnectionPool", side_effect=_fake_pool_cls):
        with pytest.raises(TimeoutError, match="pool timeout"):
            PostgresMemoryStore("postgresql://u:p@127.0.0.1:59999/db")

    assert captured["timeout"] == 3.0
    assert captured["kwargs"] == {"connect_timeout": 3}
    fake_pool.connection.assert_called_once_with(timeout=3.0)
    fake_pool.close.assert_called_once()


def test_pg_store_unreachable_dsn_fails_fast() -> None:
    """不可达 DSN 在短 connect_timeout 下快速返回，不卡死 30s。"""
    t0 = time.monotonic()
    with pytest.raises(Exception):
        PostgresMemoryStore(
            "postgresql://engram:engram@127.0.0.1:59999/engram",
            connect_timeout=0.3,
        )
    elapsed = time.monotonic() - t0
    assert elapsed < 3.0, f"expected fast failure, took {elapsed:.2f}s"
