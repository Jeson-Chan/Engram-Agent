"""stream config 的运行参数合并（CLI / TUI 共享）。

两处消费（CLI / TUI 进程内路径）的同一语义收口在此：
skill_override 恒写（空列表 = 仅自动激活）；reasoning_effort / context_window
缺省不写键 = provider 默认 / 自动推导；max_loop_steps 覆写 recursion_limit 的
loop 基数。源头值是 cli_state——统一经 ``apply_stream_knobs`` 合并。
"""

from __future__ import annotations

from typing import Any


def knobs_from_cli_state(cli_state: dict[str, Any] | None) -> dict[str, Any]:
    """CLI/TUI 的 cli_state → 旋钮源（缺省即空）。"""
    if not cli_state:
        return {}
    return {
        "skill_override": list(cli_state.get("skill_override") or []),
        "reasoning_effort": cli_state.get("reasoning_effort"),
        "context_window": cli_state.get("context_window"),
        "max_loop_steps": cli_state.get("max_loop_steps"),
    }


def apply_stream_knobs(configurable: dict[str, Any], knobs: dict[str, Any]) -> int | None:
    """把旋钮源合并进 configurable（就地），返回覆写的 loop 基数（None=用默认）。

    - skill_override 恒写（SkillInjectionMiddleware 经 _get_runtime_value 读取）
    - reasoning_effort：off/缺省不写键（provider 默认）
    - context_window：缺省不写键（策略查表自动推导）
    - max_loop_steps：写入 configurable 并作为 recursion_limit 基数返回
    """
    configurable["skill_override"] = list(knobs.get("skill_override") or [])
    effort = knobs.get("reasoning_effort")
    if effort and effort != "off":
        configurable["reasoning_effort"] = effort
    window = knobs.get("context_window")
    if window:
        configurable["context_window"] = window
    loop = knobs.get("max_loop_steps")
    if loop:
        configurable["max_loop_steps"] = int(loop)
        return int(loop)
    return None
