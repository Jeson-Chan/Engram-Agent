"""S4 SlashCommandCompleter 单测 — /skill <name> 补全 + 子命令优先 + 命令名补全。"""
from __future__ import annotations

from prompt_toolkit.document import Document

from engram.backend.app.cli.command_completer import SlashCommandCompleter
from engram.backend.app.cli.commands import get_registry


def _completions(completer, text, cursor=None):
    if cursor is None:
        cursor = len(text)
    doc = Document(text, cursor_position=cursor)
    return [c.text for c in completer.get_completions(doc, None)]


def test_skill_arg_completes_skill_name():
    c = SlashCommandCompleter(get_registry(), skill_provider=lambda: ["source-verification", "english-help"])
    assert "source-verification" in _completions(c, "/skill so")
    assert "english-help" not in _completions(c, "/skill so")  # 不匹配 so 前缀


def test_skill_subcommand_priority_over_skill_name():
    """子命令命中时只补子命令，不补 skill 名（evolve 优先于 evolution-helper）。"""
    c = SlashCommandCompleter(get_registry(), skill_provider=lambda: ["evolution-helper"])
    result = _completions(c, "/skill ev")
    assert "evolve" in result
    assert "evolution-helper" not in result  # 子命令命中，不补 skill 名


def test_skill_off_matches_subcommand_only():
    c = SlashCommandCompleter(get_registry(), skill_provider=lambda: ["off-site-tool"])
    result = _completions(c, "/skill off")
    assert "off" in result
    assert "off-site-tool" not in result  # 子命令优先


def test_skill_empty_arg_shows_subcommands_not_skills():
    c = SlashCommandCompleter(get_registry(), skill_provider=lambda: ["source-verification"])
    result = _completions(c, "/skill ")
    # 空参 → 全部子命令命中（单一来源 4 个），不补 skill 名
    assert set(result) == {"off", "list", "evolve", "info"}
    assert "source-verification" not in result


def test_skill_no_provider_no_skill_completion():
    """无 skill_provider → /skill so 无子命令命中，无补全（不崩）。"""
    c = SlashCommandCompleter(get_registry())  # 无 provider
    assert _completions(c, "/skill so") == []
    # 子命令仍补
    assert "evolve" in _completions(c, "/skill ev")


def test_skill_provider_exception_silent():
    """provider 抛异常 → 静默返空 skill（不崩）。"""
    def _boom():
        raise RuntimeError("boom")
    c = SlashCommandCompleter(get_registry(), skill_provider=_boom)
    assert _completions(c, "/skill so") == []  # 不抛


def test_command_name_completion_unchanged():
    c = SlashCommandCompleter(get_registry(), skill_provider=lambda: ["x"])
    result = _completions(c, "/hel")
    assert "/help" in result


def test_prompt_subcommand_completion():
    """command-completion：/prompt 参数补子命令（list/show/reload），不带 skill 名。"""
    c = SlashCommandCompleter(get_registry(), skill_provider=lambda: ["source-verification"])
    assert "show" in _completions(c, "/prompt s")
    assert "source-verification" not in _completions(c, "/prompt s")


def test_model_provider_completion():
    """/model 参数补 provider 名单。"""
    c = SlashCommandCompleter(
        get_registry(), provider_provider=lambda: ["qwen", "deepseek"],
    )
    assert "qwen" in _completions(c, "/model qw")


def test_effort_level_completion():
    c = SlashCommandCompleter(get_registry())
    assert set(_completions(c, "/effort ")) == {"off", "low", "medium", "high"}


def test_skill_full_name_completes():
    c = SlashCommandCompleter(get_registry(), skill_provider=lambda: ["source-verification"])
    result = _completions(c, "/skill source-verification")
    assert "source-verification" in result


def test_hint_candidates_are_not_insertable():
    """/rounds /window /memory save 的 <n>/[n] 及无参命令 usage 均为非可插入提示，CLI 端不得插入。"""
    c = SlashCommandCompleter(get_registry())
    assert _completions(c, "/rounds ") == []
    assert _completions(c, "/window ") == []
    assert _completions(c, "/rounds 5") == []
    assert _completions(c, "/memory save ") == []
    assert _completions(c, "/help ") == []


def test_memory_mcp_thinking_lang_report_completer():
    c = SlashCommandCompleter(get_registry())
    assert _completions(c, "/memory ") == ["save", "consolidate", "stats"]
    assert _completions(c, "/mcp ") == ["list", "reload"]
    assert _completions(c, "/thinking ") == ["on", "off"]
    assert _completions(c, "/lang ") == ["zh", "en"]
    assert _completions(c, "/report ") == ["--full"]
