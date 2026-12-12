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

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.document import Document

from engram.backend.app.cli.registry import CommandRegistry, CommandSpec
from engram.backend.app.i18n import t

# /skill 子命令清单——单一来源（simplify-skill-commands-and-wire-evolution）：
# usage 帮助（commands.py）与补全器共用本常量，不再两处维护。
# 无参组：不需要第二参数；带参组：后接可选 skill 名/查询/new 等。
_SKILL_SUBS_NOARG = ("off",)
_SKILL_SUBS_WITHARG = ("list", "evolve", "info")
_SKILL_SUBCOMMANDS = ("list", "off", "evolve", "info")
_PROMPT_SUBCOMMANDS = ("list", "show", "reload")
_MEMORY_SUBCOMMANDS = ("save", "consolidate", "stats", "recall")
_MCP_SUBCOMMANDS = ("list", "reload")
_LANG_OPTIONS = ("zh", "en")
_EFFORT_LEVELS = ("off", "low", "medium", "high")
_NOARG_COMMANDS = frozenset({
    "/help",
    "/expert",
    "/default",
    "/guide",
    "/tools",
})


def _spec_description(spec: CommandSpec) -> str:
    if spec.source != "builtin":
        return spec.description
    key = f"cmd.{spec.name}.desc"
    translated = t(key)
    return spec.description if translated == key else translated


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
    limit: int = 50,
    expert_mode: bool | None = None,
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
            CompletionCandidate(spec.name, _spec_description(spec))
            for spec in registry.list_all(expert_mode=expert_mode)
            if spec.name.lower().startswith(word)
        ]
        return out[:limit]

    if len(tokens) == 0:
        return []
    cmd = tokens[0].lower()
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

    def _filter_mapped(values: tuple[str, ...], meta_map: dict[str, str]) -> list[CompletionCandidate]:
        return [
            CompletionCandidate(v, meta_map[v])
            for v in values
            if v.lower().startswith(cur_lower)
        ][:limit]

    if cmd == "/skill":
        names = list(skill_names or [])
        pos1 = tokens[1].lower() if len(tokens) >= 2 else ""
        cursor_in_pos1 = len(tokens) == 2 and not trailing_space
        pos1_done = not cursor_in_pos1
        cursor_in_pos2 = (len(tokens) == 2 and trailing_space) or (
            len(tokens) == 3 and not trailing_space
        )
        _SUB_TAKES_SKILL_NAME = ("evolve", "info")

        def _subs_meta() -> list[CompletionCandidate]:
            meta_map = {
                "off": t("comp.skill.off"),
                "list": t("comp.skill.list"),
                "evolve": t("comp.skill.evolve"),
                "info": t("comp.skill.info"),
            }
            return [
                CompletionCandidate(s, meta_map.get(s, "subcommand"))
                for s in _SKILL_SUBCOMMANDS
                if s.lower().startswith(cur_lower)
            ]

        def _names_meta() -> list[CompletionCandidate]:
            return [
                CompletionCandidate(n, t("comp.skill.activate"))
                for n in names
                if n.lower().startswith(cur_lower)
            ][:limit]

        def _evolve_pos2_meta() -> list[CompletionCandidate]:
            out: list[CompletionCandidate] = []
            if "new".startswith(cur_lower):
                out.append(CompletionCandidate("new", t("comp.skill.evolve.new")))
            out.extend(_names_meta())
            return out

        if len(tokens) == 1:
            subs = _subs_meta()
            if subs:
                return subs
            return _names_meta()
        if pos1 in _SKILL_SUBCOMMANDS:
            if cursor_in_pos1:
                return _subs_meta()
            if pos1_done:
                if pos1 in _SUB_TAKES_SKILL_NAME:
                    if cursor_in_pos2:
                        return _evolve_pos2_meta() if pos1 == "evolve" else _names_meta()
                    return []
                return []
            if cursor_in_pos2:
                return _evolve_pos2_meta() if pos1 == "evolve" else _names_meta()
        if pos1 in {n.lower() for n in names}:
            if cursor_in_pos1:
                return _names_meta()
            return []
        if cursor_in_pos1:
            subs = _subs_meta()
            if subs:
                return subs
            return _names_meta()
        return []

    if cmd == "/memory":
        pos1 = tokens[1].lower() if len(tokens) >= 2 else ""
        cursor_in_pos2 = (len(tokens) == 2 and trailing_space) or (
            len(tokens) == 3 and not trailing_space
        )
        if at_first_arg:
            return _filter_mapped(
                _MEMORY_SUBCOMMANDS,
                {
                    "save": t("comp.memory.save"),
                    "consolidate": t("comp.memory.consolidate"),
                    "stats": t("comp.memory.stats"),
                    "recall": t("comp.memory.recall"),
                },
            )
        if pos1 == "save" and cursor_in_pos2:
            return [CompletionCandidate("[n]", t("usage./memory.save.arg"), insertable=False)]
        return []

    if cmd == "/mcp":
        if first_arg_filled:
            return []
        return _filter_mapped(
            _MCP_SUBCOMMANDS,
            {
                "list": t("comp.mcp.list"),
                "reload": t("comp.mcp.reload"),
            },
        )

    if cmd == "/lang":
        if first_arg_filled:
            return []
        return _filter_mapped(
            _LANG_OPTIONS,
            {
                "zh": t("comp.lang.zh"),
                "en": t("comp.lang.en"),
            },
        )

    if cmd == "/report":
        if len(tokens) == 1 and trailing_space:
            return [
                CompletionCandidate("--full", t("usage./report.full")),
                CompletionCandidate("[topic]", t("usage./report.topic"), insertable=False),
            ]
        if len(tokens) == 2 and not trailing_space:
            if "--full".startswith(cur_lower):
                return [CompletionCandidate("--full", t("usage./report.full"))]
            return []
        if len(tokens) == 2 and trailing_space and tokens[1].lower() == "--full":
            return [CompletionCandidate("[topic]", t("usage./report.topic"), insertable=False)]
        return []

    if cmd == "/model":
        if first_arg_filled:
            return []
        return _filter(list(providers or []), t("comp.model.provider"))

    if cmd == "/effort":
        if first_arg_filled:
            return []
        return _filter(_EFFORT_LEVELS, t("comp.effort.level"))

    if cmd == "/prompt":
        if first_arg_filled:
            return []
        return _filter_mapped(
            _PROMPT_SUBCOMMANDS,
            {
                "list": t("comp.prompt.list"),
                "show": t("comp.prompt.show"),
                "reload": t("comp.prompt.reload"),
            },
        )

    if cmd == "/rounds":
        if not at_first_arg:
            return []
        return [CompletionCandidate("<n>", t("comp.rounds.arg"), insertable=False)]

    if cmd == "/window":
        if not at_first_arg:
            return []
        return [CompletionCandidate("<n>", t("comp.window.arg"), insertable=False)]

    if cmd == "/subagent":
        if expert_mode is False:
            return []
        if len(tokens) == 1 and trailing_space:
            return [
                CompletionCandidate("auto", t("comp.subagent.auto")),
                CompletionCandidate("<n>", t("comp.subagent.n"), insertable=False),
            ][:limit]
        if len(tokens) == 2 and not trailing_space:
            if tokens[1].isdigit():
                return [CompletionCandidate("<n>", t("comp.subagent.n"), insertable=False)][:limit]
            if "auto".startswith(cur_lower):
                return [CompletionCandidate("auto", t("comp.subagent.auto"))][:limit]
            return []
        return []

    if cmd == "/pi":
        if expert_mode is False:
            return []
        if len(tokens) == 1 and trailing_space:
            return [CompletionCandidate("<task>", t("comp.pi.task"), insertable=False)][:limit]
        return []

    if cmd in _NOARG_COMMANDS:
        if at_first_arg and trailing_space:
            return [CompletionCandidate(cmd, t(f"usage.{cmd}"), insertable=False)]
        return []

    return []


class SlashCommandCompleter(Completer):
    """prompt_toolkit 适配层：共享 ``completion_candidates`` 驱动 CLI 补全。"""

    def __init__(
        self,
        registry: CommandRegistry,
        skill_provider: Callable[[], list[str]] | None = None,
        provider_provider: Callable[[], list[str]] | None = None,
        mode_provider: Callable[[], str] | None = None,
    ) -> None:
        self._registry = registry
        self._skill_provider = skill_provider
        self._provider_provider = provider_provider
        self._mode_provider = mode_provider

    def get_completions(self, document: Document, complete_event: Any) -> Iterator[Completion]:
        def _safe(fn: Callable[[], list[str]] | None) -> list[str]:
            if fn is None:
                return []
            try:
                return fn() or []
            except Exception:
                return []

        expert_mode: bool | None = None
        if self._mode_provider is not None:
            try:
                expert_mode = self._mode_provider() == "expert"
            except Exception:
                expert_mode = None

        candidates = completion_candidates(
            document.text_before_cursor,
            self._registry,
            skill_names=_safe(self._skill_provider),
            providers=_safe(self._provider_provider),
            expert_mode=expert_mode,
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
