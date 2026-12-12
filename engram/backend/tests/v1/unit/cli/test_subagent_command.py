"""Phase 1 /subagent expert-only command, completion, and gateway/stream_knobs tests."""
from __future__ import annotations

from io import StringIO
from types import SimpleNamespace
from typing import Any

from rich.console import Console

from engram.backend.app.cli.command_completer import completion_candidates
from engram.backend.app.cli.commands import (
    MAX_SUBAGENT_COUNT,
    get_registry,
    handle_command,
    parse_subagent_arg,
)
from engram.backend.app.gateway.execution_api import ExecutionRequest, _build_graph_config
from engram.backend.app.gateway.stream_knobs import apply_stream_knobs, knobs_from_cli_state


def _make_console() -> Console:
    return Console(file=StringIO(), width=120)


def _out(console: Console) -> str:
    return str(getattr(console.file, "getvalue")())


def test_default_mode_blocks_subagent_command_and_hides_completion() -> None:
    reg = get_registry()
    spec = reg.get("/subagent")
    assert spec is not None
    assert spec.expert_only is True

    default_specs = [s.name for s in reg.list_all(expert_mode=False)]
    assert "/subagent" not in default_specs

    con = _make_console()
    handle_command("/help", con, None, {"mode": "default"}, None)
    assert "/subagent" not in _out(con)

    default_cands = [c.text for c in completion_candidates("/sub", reg, expert_mode=False)]
    assert "/subagent" not in default_cands
    assert completion_candidates("/subagent ", reg, expert_mode=False) == []


def test_default_mode_rejects_subagent_execution_and_prompts_expert() -> None:
    con = _make_console()
    state: dict[str, Any] = {"mode": "default", "subagent_policy": "auto"}
    handle_command("/subagent 3 analyze topic", con, None, state, None)
    assert "pending_dispatch" not in state
    out = _out(con)
    assert "/expert" in out
    assert state["mode"] == "default"


def test_expert_mode_subagent_policy_and_dispatch_parsing() -> None:
    assert parse_subagent_arg("") == {"action": "status"}
    assert parse_subagent_arg("auto") == {"action": "set_policy", "policy": "auto", "valid": True}
    assert parse_subagent_arg("3") == {"action": "set_policy", "policy": 3, "valid": True}
    assert parse_subagent_arg("6") == {"action": "set_policy", "policy": 6, "valid": False}
    assert parse_subagent_arg("0") == {"action": "set_policy", "policy": 0, "valid": False}
    assert parse_subagent_arg("-1") == {"action": "set_policy", "policy": -1, "valid": False}
    assert parse_subagent_arg("3 compare A and B") == {
        "action": "dispatch",
        "mode": "count",
        "count": 3,
        "query": "compare A and B",
        "valid": True,
    }
    assert parse_subagent_arg("6 compare A and B") == {
        "action": "dispatch",
        "mode": "count",
        "count": 6,
        "query": "compare A and B",
        "valid": False,
    }
    assert parse_subagent_arg("compare A and B") == {
        "action": "dispatch",
        "mode": "auto",
        "count": None,
        "query": "compare A and B",
        "valid": True,
    }


def test_expert_mode_subagent_command_execution() -> None:
    state: dict[str, Any] = {"mode": "expert", "subagent_policy": "auto"}

    # No args -> status
    con = _make_console()
    handle_command("/subagent", con, None, state, None)
    assert "auto" in _out(con)
    assert str(MAX_SUBAGENT_COUNT) in _out(con)

    # Set numeric policy
    con = _make_console()
    handle_command("/subagent 3", con, None, state, None)
    assert state["subagent_policy"] == 3

    # Invalid counts rejected without clobbering policy
    for bad in ("6", "0", "-1", "6 research foo"):
        con = _make_console()
        handle_command(f"/subagent {bad}", con, None, state, None)
        assert state["subagent_policy"] == 3
        assert "pending_dispatch" not in state

    # Set auto
    con = _make_console()
    handle_command("/subagent auto", con, None, state, None)
    assert state["subagent_policy"] == "auto"

    # Dispatch with count + query
    handle_command("/subagent 3 research quantum computing", _make_console(), None, state, None)
    assert state["pending_dispatch"] == {
        "query": "research quantum computing",
        "subagent_dispatch": {"mode": "count", "count": 3, "explicit": True},
    }

    # Dispatch with query only
    state.pop("pending_dispatch", None)
    handle_command("/subagent research AI safety", _make_console(), None, state, None)
    assert state["pending_dispatch"] == {
        "query": "research AI safety",
        "subagent_dispatch": {"mode": "auto", "count": None, "explicit": True},
    }

    # /default resets subagent_policy back to auto
    state["subagent_policy"] = 4
    handle_command("/default", _make_console(), None, state, None)
    assert state["subagent_policy"] == "auto"
    assert state["pending_expert_mode"] is False


def test_expert_mode_subagent_argument_completions() -> None:
    reg = get_registry()
    cands = completion_candidates("/subagent ", reg, expert_mode=True)
    assert [c.text for c in cands] == ["auto", "<n>"]
    assert cands[0].insertable is True
    assert cands[1].insertable is False

    prefix_auto = completion_candidates("/subagent au", reg, expert_mode=True)
    assert [c.text for c in prefix_auto] == ["auto"]
    assert prefix_auto[0].insertable is True

    prefix_num = completion_candidates("/subagent 3", reg, expert_mode=True)
    assert [c.text for c in prefix_num] == ["<n>"]
    assert prefix_num[0].insertable is False

    assert completion_candidates("/subagent foo", reg, expert_mode=True) == []
    assert completion_candidates("/subagent 3 ", reg, expert_mode=True) == []
    assert completion_candidates("/subagent auto ", reg, expert_mode=True) == []


def test_execution_request_and_stream_knobs_propagation() -> None:
    req = ExecutionRequest(
        message="analyze X",
        subagent_dispatch={"mode": "count", "count": 3, "explicit": True},
        specialist_override="pi",
    )
    knobs = req.runtime_knobs()
    assert knobs["subagent_dispatch"] == {"mode": "count", "count": 3, "explicit": True}
    assert knobs["specialist_override"] == "pi"

    ctx = SimpleNamespace(
        run_id="r1",
        thread_id="t1",
        journal=None,
        output_dir="o",
        config=SimpleNamespace(
            runtime=SimpleNamespace(
                expert_mode=True,
                plan_enabled=True,
                timezone="UTC",
                max_loop_steps=10,
                graph_node_multiplier=4,
            )
        ),
    )
    rt = SimpleNamespace(researcher_model_name="deepseek-chat")
    cfg = _build_graph_config(rt, ctx, expert_mode=True, model=None, knobs=knobs)
    assert cfg["configurable"]["subagent_dispatch"] == {"mode": "count", "count": 3, "explicit": True}
    assert cfg["configurable"]["specialist_override"] == "pi"

    cli_knobs = knobs_from_cli_state({
        "subagent_dispatch": {"mode": "auto", "count": None, "explicit": True},
        "specialist_override": "pi",
    })
    configurable: dict[str, Any] = {}
    apply_stream_knobs(configurable, cli_knobs)
    assert configurable["subagent_dispatch"] == {"mode": "auto", "count": None, "explicit": True}
    assert configurable["specialist_override"] == "pi"
