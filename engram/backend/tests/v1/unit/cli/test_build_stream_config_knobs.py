"""Gateway 执行参数旋钮合并回归 — 验证 ExecutionRequest.runtime_knobs 与 _build_graph_config。"""
from __future__ import annotations

from types import SimpleNamespace

from engram.backend.app.gateway.execution_api import _build_graph_config
from engram.backend.app.gateway.stream_knobs import apply_stream_knobs, knobs_from_cli_state


def _ctx(max_loop_steps: int = 4, multiplier: int = 3) -> SimpleNamespace:
    return SimpleNamespace(
        run_id="r1",
        thread_id="t1",
        journal=None,
        output_dir="o",
        config=SimpleNamespace(
            runtime=SimpleNamespace(
                expert_mode=False,
                plan_enabled=True,
                timezone="UTC",
                max_loop_steps=max_loop_steps,
                graph_node_multiplier=multiplier,
            )
        ),
    )


def _runtime() -> SimpleNamespace:
    return SimpleNamespace(researcher_model_name="deepseek-chat")


def test_cli_state_knobs_merge_into_config() -> None:
    state = {
        "skill_override": ["find-skills"],
        "reasoning_effort": "low",
        "context_window": 32000,
        "max_loop_steps": 10,
    }
    cfg = _build_graph_config(
        _runtime(),
        _ctx(),
        expert_mode=False,
        model=None,
        knobs=knobs_from_cli_state(state),
    )
    assert cfg["configurable"]["skill_override"] == ["find-skills"]
    assert cfg["configurable"]["reasoning_effort"] == "low"
    assert cfg["configurable"]["context_window"] == 32000
    assert cfg["recursion_limit"] == 10 * 3


def test_cli_state_none_is_baseline() -> None:
    cfg = _build_graph_config(_runtime(), _ctx(), expert_mode=None, model=None, knobs=None)
    assert "reasoning_effort" not in cfg["configurable"]
    assert "context_window" not in cfg["configurable"]
    assert cfg["recursion_limit"] == 4 * 3


def test_off_effort_and_empty_overrides_no_keys() -> None:
    cfg = _build_graph_config(
        _runtime(),
        _ctx(),
        expert_mode=None,
        model=None,
        knobs=knobs_from_cli_state({"reasoning_effort": "off"}),
    )
    assert "reasoning_effort" not in cfg["configurable"]
    assert cfg["configurable"]["skill_override"] == []


def test_shared_helper_single_source() -> None:
    """CLI / TUI / 网关共用 stream_knobs 合并规则（单点维护）。"""
    configurable: dict = {}
    loop = apply_stream_knobs(
        configurable,
        knobs_from_cli_state({"max_loop_steps": 7, "skill_override": ["x"]}),
    )
    assert loop == 7
    assert configurable["skill_override"] == ["x"]
