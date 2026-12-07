"""Batch 1 regression tests: i18n, /memory save [n], /lang, per-command completion, banner, Aurora widgets."""

from __future__ import annotations

from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console

from engram.backend.app.cli.banner import _ACCENT_COLOR, _LETTER_COLOR, _SHADOW_COLOR, render_banner, render_logo
from engram.backend.app.cli.command_completer import completion_candidates
from engram.backend.app.cli.commands import get_registry, handle_command
from engram.backend.app.i18n import get_locale, set_locale, t
from engram.backend.app.tui import theme
from engram.backend.app.tui.spec_header import SpecHeader


@pytest.fixture(autouse=True)
def _restore_locale(monkeypatch: pytest.MonkeyPatch):
    orig = get_locale()
    yield
    set_locale(orig)


def test_i18n_locale_switch_and_persist(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    assert set_locale("en", persist_env_path=env_file) == "en"
    assert get_locale() == "en"
    assert env_file.read_text(encoding="utf-8").strip() == "ENGRAM_LOCALE=en"
    assert "Long-term memory" in t("banner.tagline")

    assert set_locale("zh", persist_env_path=env_file) == "zh"
    assert get_locale() == "zh"
    assert env_file.read_text(encoding="utf-8").strip() == "ENGRAM_LOCALE=zh"

    with pytest.raises(ValueError):
        set_locale("fr")


def test_remember_removed_and_memory_save_turns() -> None:
    reg = get_registry()
    assert reg.get("/remember") is None
    assert reg.get("/lang") is not None

    calls: list[dict[str, Any]] = []

    class _Gw:
        def save_memory_turns(self, session_id: str, *, turns: int = 1, user_id: str = "default-user"):
            calls.append({"session_id": session_id, "turns": turns, "user_id": user_id})
            return {"saved_count": 2, "saved_ids": ["m1", "m2"], "turns_scanned": turns}

    buf = StringIO()
    con = Console(file=buf, width=120)
    state: dict[str, Any] = {"user_id": "alice"}

    # No session yet -> friendly hint
    handle_command("/memory save", con, None, state, _Gw())
    assert not calls

    # Invalid turn arg -> usage
    handle_command("/memory save 0", con, None, state, _Gw(), session_id="s1")
    handle_command("/memory save abc", con, None, state, _Gw(), session_id="s1")
    assert not calls

    # Default turns=1 and explicit turns=3
    handle_command("/memory save", con, None, state, _Gw(), session_id="s1")
    handle_command("/memory save 3", con, None, state, _Gw(), session_id="s1")
    assert calls == [
        {"session_id": "s1", "turns": 1, "user_id": "alice"},
        {"session_id": "s1", "turns": 3, "user_id": "alice"},
    ]


def test_lang_command_toggles_and_updates_descriptions(monkeypatch: pytest.MonkeyPatch) -> None:
    set_locale("zh")
    monkeypatch.setattr("engram.backend.app.cli.commands.Path.exists", lambda self: False)
    buf = StringIO()
    con = Console(file=buf, width=120)
    state: dict[str, Any] = {}

    handle_command("/lang", con, None, state, None)
    assert get_locale() == "en"
    assert state["pending_locale_change"] == "en"
    assert get_registry().get("/help").description == t("cmd./help.desc")

    handle_command("/lang zh", con, None, state, None)
    assert get_locale() == "zh"
    assert state["pending_locale_change"] == "zh"


def test_per_command_completion_candidates() -> None:
    set_locale("zh")
    reg = get_registry()

    all_cmds = [c.text for c in completion_candidates("/", reg)]
    assert "/lang" in all_cmds
    assert "/remember" not in all_cmds

    mem_sub = [c.text for c in completion_candidates("/memory ", reg)]
    assert mem_sub == ["save", "consolidate", "stats"]
    mem_save_arg = completion_candidates("/memory save ", reg)
    assert len(mem_save_arg) == 1
    assert mem_save_arg[0].text == "[n]" and mem_save_arg[0].insertable is False

    assert [c.text for c in completion_candidates("/mcp ", reg)] == ["list", "reload"]
    assert [c.text for c in completion_candidates("/thinking ", reg)] == ["on", "off"]
    assert [c.text for c in completion_candidates("/lang ", reg)] == ["zh", "en"]

    rep_cands = completion_candidates("/report ", reg)
    assert [c.text for c in rep_cands] == ["--full", "[topic]"]
    assert rep_cands[0].insertable is True
    assert rep_cands[1].insertable is False

    for cmd in ("/help", "/expert", "/default", "/guide", "/expand", "/tools", "/thread"):
        cands = completion_candidates(f"{cmd} ", reg)
        assert len(cands) == 1
        assert cands[0].text == cmd
        assert cands[0].insertable is False


def test_banner_and_brutalist_theme_widgets() -> None:
    assert _LETTER_COLOR == "#F2F2EE"
    assert _SHADOW_COLOR == "#3A3F47"
    assert _ACCENT_COLOR == "#EA580C"

    logo = render_logo()
    compact_logo = render_logo(compact=True)
    assert logo.plain.count("\n") == 5
    assert compact_logo.plain.count("\n") == 5
    assert max(len(line) for line in compact_logo.plain.splitlines()) < 50

    set_locale("en")
    banner_en = render_banner("ENGRAM")
    assert "ENGRAM // SYS.V1.0" in banner_en.plain
    assert "Long-term memory research agent" in banner_en.plain

    assert theme.BG == "#0E0F10"
    assert theme.BORDER_FOCUS == "#F97316"
    assert not hasattr(theme, "aurora_color")

    header = SpecHeader()
    header.update_state({"mode": "expert", "gateway_state": "online"}, thread_title="Alpha")
    rendered = header.render()
    assert rendered is not None
