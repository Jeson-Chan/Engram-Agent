from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from engram.backend.agents.memory.adapters.pg_store import PostgresMemoryStore
from engram.backend.agents.memory.adapters.redis_store import RedisMemoryStore
from engram.backend.agents.memory.bootstrap import (
    reset_memory_provider,
    shutdown_memory_worker,
)
from engram.backend.agents.memory.config import get_memory_config, set_memory_config
from engram.backend.agents.memory.strategies.default.store import MarkdownFileStore
from engram.backend.agents.memory.strategies.default.strategy import build_default_provider


@pytest.fixture(autouse=True)
def _clean_memory_singletons():
    original = get_memory_config()
    reset_memory_provider()
    shutdown_memory_worker(timeout=1.0)
    yield
    shutdown_memory_worker(timeout=1.0)
    reset_memory_provider()
    set_memory_config(original)


class TestBuildDefaultProviderDegradation:
    def test_both_unreachable_degrades_to_markdown_with_warnings_and_journal(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setenv("ENGRAM_MEMORY_PG_DSN", "postgresql://u:p@127.0.0.1:59999/db")
        monkeypatch.setenv("ENGRAM_MEMORY_CONNECT_TIMEOUT", "0.2")
        set_memory_config(
            replace(
                get_memory_config(),
                use="default",
                storage_path=str(tmp_path),
                redis_url="redis://127.0.0.1:59998/0",
            )
        )
        events: list[tuple[str, dict]] = []

        def _journal(ev: str, payload: dict) -> None:
            events.append((ev, payload))

        with patch.object(
            PostgresMemoryStore, "__init__", side_effect=TimeoutError("pg unreachable")
        ), patch("redis.Redis.from_url", side_effect=ConnectionError("redis unreachable")):
            with caplog.at_level(logging.WARNING):
                provider = build_default_provider(journal=_journal)

        assert isinstance(provider.store(), MarkdownFileStore)
        assert len(provider.degradation_warnings) >= 2
        assert any("Redis" in w for w in provider.degradation_warnings)
        assert any("Postgres" in w for w in provider.degradation_warnings)
        assert any(ev == "memory.degraded" for ev, _ in events)
        assert any("unreachable" in r.message or "falling back" in r.message for r in caplog.records)

    def test_only_pg_unreachable_keeps_redis_tier(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        import fakeredis

        monkeypatch.setenv("ENGRAM_MEMORY_PG_DSN", "postgresql://u:p@127.0.0.1:59999/db")
        set_memory_config(
            replace(
                get_memory_config(),
                use="default",
                storage_path=str(tmp_path),
                redis_url="redis://localhost:6379/0",
            )
        )
        fake_redis = fakeredis.FakeStrictRedis(decode_responses=True)
        events: list[tuple[str, dict]] = []

        with patch.object(
            PostgresMemoryStore, "__init__", side_effect=TimeoutError("pg down")
        ), patch("redis.Redis.from_url", return_value=fake_redis):
            provider = build_default_provider(journal=lambda e, p: events.append((e, p)))

        assert isinstance(provider.store(), RedisMemoryStore)
        assert len(provider.degradation_warnings) == 1
        assert "Postgres" in provider.degradation_warnings[0]
        assert events and events[0][0] == "memory.degraded"

    def test_only_redis_unreachable_keeps_pg_tier(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("ENGRAM_MEMORY_PG_DSN", "postgresql://u:p@localhost:5432/db")
        set_memory_config(
            replace(
                get_memory_config(),
                use="default",
                storage_path=str(tmp_path),
                redis_url="redis://127.0.0.1:59998/0",
            )
        )
        fake_pg = MagicMock(spec=PostgresMemoryStore)
        fake_pg.list_all.return_value = []
        events: list[tuple[str, dict]] = []

        with patch(
            "engram.backend.agents.memory.adapters.pg_store.PostgresMemoryStore",
            return_value=fake_pg,
        ), patch("redis.Redis.from_url", side_effect=ConnectionError("redis down")):
            provider = build_default_provider(journal=lambda e, p: events.append((e, p)))

        assert provider.store() is fake_pg
        assert len(provider.degradation_warnings) == 1
        assert "Redis" in provider.degradation_warnings[0]
        assert events and events[0][0] == "memory.degraded"


class TestBootstrapAndTuiDegradation:
    def test_bootstrap_runtime_and_tui_open_when_pg_and_redis_unreachable(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from langchain_core.language_models.fake_chat_models import FakeListChatModel

        from engram.backend.app.bootstrap import bootstrap_runtime
        from engram.backend.app.tui.app import EngramTUI
        from engram.backend.app.tui.conversation import ConversationLog

        monkeypatch.setenv("ENGRAM_MEMORY_USE", "default")
        monkeypatch.setenv("ENGRAM_MEMORY_STORAGE_PATH", str(tmp_path / "mem"))
        monkeypatch.setenv("ENGRAM_MEMORY_PG_DSN", "postgresql://u:p@127.0.0.1:59999/db")
        monkeypatch.setenv("ENGRAM_REDIS_URL", "redis://127.0.0.1:59998/0")
        monkeypatch.setenv("ENGRAM_MEMORY_CONNECT_TIMEOUT", "0.2")
        monkeypatch.setenv("ENGRAM_MCP_ENABLED", "false")
        monkeypatch.setenv("ENGRAM_SANDBOX_USE", "")
        monkeypatch.setenv("ENGRAM_SKILL_ENABLED", "false")
        monkeypatch.setenv("ENGRAM_MULTIAGENT_ENABLED", "false")
        monkeypatch.setenv("ENGRAM_LOGS_ROOT", str(tmp_path / "logs"))

        fake_llm = FakeListChatModel(responses=["ok"])
        fake_leader = MagicMock()
        fake_leader.graph = MagicMock()

        with patch(
            "engram.backend.agents.config.model_router.ModelRouter.build_single",
            return_value=fake_llm,
        ), patch(
            "engram.backend.app.bootstrap.make_lead_agent",
            return_value=fake_leader,
        ), patch.object(
            PostgresMemoryStore, "__init__", side_effect=TimeoutError("pg timeout")
        ), patch(
            "redis.Redis.from_url", side_effect=ConnectionError("redis refused")
        ):
            runtime = bootstrap_runtime(provider="deepseek", model="fake-model")

        assert isinstance(runtime.capability_registry.memory_provider.store(), MarkdownFileStore)
        assert runtime.startup_warnings
        assert any("Redis" in w or "Postgres" in w for w in runtime.startup_warnings)

        events_text = (runtime.thread_dir / "thread-events.jsonl").read_text(encoding="utf-8")
        assert "memory.degraded" in events_text

        from engram.backend.app.gateway.views import runtime_status_from_runtime
        from engram.backend.app.tui.cockpit import GatewayClient

        status_payload = runtime_status_from_runtime(runtime).model_dump()
        gw = GatewayClient(base_url="http://127.0.0.1:1")
        gw.status = lambda: status_payload

        async def _check_tui() -> None:
            from engram.backend.app.i18n import t

            app = EngramTUI(gateway_client=gw)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.1)
                tip = app.query_one("#tip")
                assert t("welcome.tip.warnings", count=len(runtime.startup_warnings)) in str(tip.render())
                app._enter_conversation_mode()
                await pilot.pause(0.1)
                conv = app.query_one(ConversationLog)
                rendered = "\n".join(line.text for line in conv.lines)
                assert "⚠" in rendered

        asyncio.run(_check_tui())
