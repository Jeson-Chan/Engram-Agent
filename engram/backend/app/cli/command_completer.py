"""command_completer — ``/`` 命令补全（CLI prompt_toolkit + TUI 浮层共用）。

共享候选规则（command-completion D2，两端同构）：
- 命令名位（``/`` 开头、无空格）→ 注册表命令名前缀过滤（带描述）
- ``/skill <arg>`` → 子命令（无参组/带参组，单一来源）优先，无命中补 skill 名
- ``/model <arg>`` → provider 列表
- ``/effort <arg>`` → off/low/medium/high
- ``/prompt <arg>`` → list/show/reload
- 其他命令参数位 → 无候选

CLI 用 ``SlashCommandCompleter`` 包装为 prompt_toolkit Completion；
TUI 用 ``completion_candidates`` 直接驱动补全浮层。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.document import Document

from engram.backend.app.cli.registry import CommandRegistry

# /skill 子命令清单——单一来源（simplify-skill-commands-and-wire-evolution）：
# usage 帮助（commands.py）与补全器共用本常量，不再两处维护。
# 无参组：不需要第二参数；带参组：后接可选 skill 名/查询/new 等。
_SKILL_SUBS_NOARG = ("off",)
_SKILL_SUBS_WITHARG = ("list", "evolve", "info")
_SKILL_SUBCOMMANDS = ("list", "off", "evolve", "info")
_PROMPT_SUBCOMMANDS = ("list", "show", "reload")
_EFFORT_LEVELS = ("off", "low", "medium", "high")


@dataclass(frozen=True)
class CompletionCandidate:
    """一条补全候选：text = 待补全词，meta = 展示用说明。

    ``insertable=False`` 是纯展示提示（``/rounds``、``/window`` 的 ``<n>``）：
    TUI 浮层可用于提示取值，但 Enter/Tab 不得把它写进输入框；CLI 端
    prompt_toolkit 没有纯展示补全的概念，直接跳过。
    """

    text: str
    meta: str = ""
    insertable: bool = True


def completion_candidates(
    text_before_cursor: str,
    registry: CommandRegistry,
    skill_names: list[str] | None = None,
    providers: list[str] | None = None,
    limit: int = 8,
) -> list[CompletionCandidate]:
    """光标前文本 → 候选列表（前缀过滤、子命令优先、最多 limit 条）。"""
    line = text_before_cursor.lstrip()
    if not line.startswith("/"):
        return []

    trailing_space = line.endswith(" ") or line.endswith("\t")
    tokens = line.split()

    # 命令名位：仅有单个 token 且不在参数位
    if len(tokens) == 1 and not trailing_space:
        word = tokens[0].lower()
        out = [
            CompletionCandidate(spec.name, spec.description)
            for spec in registry.list_all()
            if spec.name.lower().startswith(word)
        ]
        return out[:limit]

    if len(tokens) == 0:
        return []
    cmd = tokens[0]
    current = "" if trailing_space else tokens[-1]
    cur_lower = current.lower()

    # 参数位置语义（fix-tui-smoke-issues）：候选只出现在对应的参数位。
    # 首参数位 = (1 token + trailing space) 或 (2 tokens 且光标在第 2 token 内)；
    # 参数已填 = 首参数已完成输入（tokens >= 2 且 trailing space，或 tokens >= 3）。
    at_first_arg = (len(tokens) == 1 and trailing_space) or (
        len(tokens) == 2 and not trailing_space
    )
    first_arg_filled = (len(tokens) == 2 and trailing_space) or len(tokens) >= 3

    def _filter(values: tuple[str, ...] | list[str], meta: str) -> list[CompletionCandidate]:
        return [CompletionCandidate(v, meta) for v in values if v.lower().startswith(cur_lower)][:limit]

    if cmd == "/skill":
        # 首参身份分流（fix-tui-smoke-issues 补录 + fix-skill-command-and-panel-polish
        # 单一来源）：子命令（无参组/带参组）或 skill 名（激活式）。
        # 位置变量（光标在哪个参数位、该位是否已完成）：
        names = list(skill_names or [])
        pos1 = tokens[1].lower() if len(tokens) >= 2 else ""
        cursor_in_pos1 = len(tokens) == 2 and not trailing_space
        pos1_done = not cursor_in_pos1  # trailing（位空+已完成）或已在 pos2
        # trailing space = 光标前是空格、当前参数位为空（"/skill enable " 光标在 pos2 空位）
        cursor_in_pos2 = (len(tokens) == 2 and trailing_space) or (
            len(tokens) == 3 and not trailing_space
        )
        pos2_done = (len(tokens) == 3 and trailing_space) or len(tokens) >= 4
        # 带参子命令中第二参支持补全 skill 名的（list 接自由查询词，不补 skill 名）
        _SUB_TAKES_SKILL_NAME = ("evolve", "info")

        def _subs_meta() -> list[CompletionCandidate]:
            """子命令候选：meta 按组标注用途（单一来源口径）。

            封闭清单不截断（limit 只约束 skill 名候选）——4 个子命令全量呈现。
            """
            meta_map = {
                "off": "关闭当前会话的强制 skill 激活",
                "list": "列出或按关键词搜索 skill（[query]）",
                "evolve": "触发自进化巡检、修复或新建 skill（[<name>|new]）",
                "info": "查看 skill 指标、进化与评估详情（[<name>]）",
            }
            return [
                CompletionCandidate(s, meta_map.get(s, "subcommand"))
                for s in _SKILL_SUBCOMMANDS
                if s.lower().startswith(cur_lower)
            ]

        def _names_meta() -> list[CompletionCandidate]:
            return [
                CompletionCandidate(n, "skill — 激活")
                for n in names
                if n.lower().startswith(cur_lower)
            ][:limit]

        def _evolve_pos2_meta() -> list[CompletionCandidate]:
            out: list[CompletionCandidate] = []
            if "new".startswith(cur_lower):
                out.append(CompletionCandidate("new", "从模式沉淀新 skill（[name] <pattern>）"))
            out.extend(_names_meta())
            return out

        if len(tokens) == 1:
            # "/skill " —— 空首参位：子命令优先，无命中补 skill 名
            subs = _subs_meta()
            if subs:
                return subs
            return _names_meta()
        if pos1 in _SKILL_SUBCOMMANDS:
            # 首参是子命令
            if cursor_in_pos1:
                return _subs_meta()  # 零增益（CLI Tab 加空格）
            if pos1_done:
                if pos1 in _SUB_TAKES_SKILL_NAME:
                    if cursor_in_pos2:
                        return _evolve_pos2_meta() if pos1 == "evolve" else _names_meta()
                    return []  # pos2_done：重复根因切断点
                return []  # off / list 完成即止
            if cursor_in_pos2:
                return _evolve_pos2_meta() if pos1 == "evolve" else _names_meta()
        if pos1 in {n.lower() for n in names}:
            # 首参是 skill 名（激活式）
            if cursor_in_pos1:
                return _names_meta()  # 零增益候选（CLI Tab 加空格）
            return []  # 名字已完成：不给第二层（"/skill x x" 根因切断点）
        # 首参是前缀输入中：子命令优先，无命中补 skill 名（纠错路径）
        if cursor_in_pos1:
            subs = _subs_meta()
            if subs:
                return subs
            return _names_meta()
        return []
    if cmd == "/model":
        # 单参数命令：参数已填后不再出候选（防止 Tab 接受 → Changed → 再弹循环）
        if first_arg_filled:
            return []
        return _filter(list(providers or []), "provider")
    if cmd == "/effort":
        if first_arg_filled:
            return []
        return _filter(_EFFORT_LEVELS, "level")
    if cmd == "/prompt":
        if first_arg_filled:
            return []
        return _filter(_PROMPT_SUBCOMMANDS, "subcommand")
    # spec command-completion：/rounds /window 参数位显示取值提示（不强制选中、
    # 不可插入——用户要自己敲数字，补全不能把 "<n>" 写进输入框）。
    # 提示只在空参数位展示（已填数字/ off 后不再弹）。
    if cmd == "/rounds":
        if not at_first_arg:
            return []
        return [CompletionCandidate("<n>", "轮数（≥1 整数）/ off", insertable=False)]
    if cmd == "/window":
        if not at_first_arg:
            return []
        return [CompletionCandidate("<n>", "token 数（≥1000）/ off", insertable=False)]
    return []


class SlashCommandCompleter(Completer):
    """prompt_toolkit 适配层：共享 ``completion_candidates`` 驱动 CLI 补全。"""

    def __init__(
        self,
        registry: CommandRegistry,
        skill_provider: Callable[[], list[str]] | None = None,
        provider_provider: Callable[[], list[str]] | None = None,
    ) -> None:
        self._registry = registry
        self._skill_provider = skill_provider
        self._provider_provider = provider_provider

    def get_completions(self, document: Document, complete_event):  # type: ignore[no-untyped-def]
        def _safe(fn: Callable[[], list[str]] | None) -> list[str]:
            if fn is None:
                return []
            try:
                return fn() or []
            except Exception:
                return []

        candidates = completion_candidates(
            document.text_before_cursor,
            self._registry,
            skill_names=_safe(self._skill_provider),
            providers=_safe(self._provider_provider),
        )
        if not candidates:
            return
        word = document.get_word_before_cursor(WORD=True)
        for c in candidates:
            if not c.insertable:
                continue
            yield Completion(
                text=c.text,
                start_position=-len(word),
                display=c.text,
                display_meta=c.meta,
            )