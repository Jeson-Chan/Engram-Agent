"""command-completion — 共享候选函数单测（TUI/CLI 同源）。"""
from __future__ import annotations

from engram.backend.app.cli.command_completer import completion_candidates
from engram.backend.app.cli.commands import get_registry
from engram.backend.app.i18n import get_locale, set_locale


def _texts(items) -> list[str]:
    return [c.text for c in items]


def test_slash_shows_command_names_with_meta():
    items = completion_candidates("/", get_registry(), limit=50)
    names = _texts(items)
    assert "/help" in names and "/skill" in names and "/rounds" in names
    help_item = next(c for c in items if c.text == "/help")
    assert help_item.meta  # 描述非空


def test_prefix_filter_case_insensitive():
    items = completion_candidates("/ROU", get_registry())
    assert _texts(items) == ["/rounds"]


def test_non_slash_no_candidates():
    assert completion_candidates("hello", get_registry()) == []
    assert completion_candidates("", get_registry()) == []


def test_skill_arg_subcommand_priority():
    items = completion_candidates("/skill ev", get_registry(), skill_names=["evolution-helper"])
    assert _texts(items) == ["evolve"]
    assert "自进化" in items[0].meta and "subcommand" not in items[0].meta


def test_skill_arg_skill_names_when_no_subcommand_match():
    items = completion_candidates("/skill so", get_registry(), skill_names=["source-verification", "x"])
    assert _texts(items) == ["source-verification"]
    assert items[0].meta == "skill — 激活"


def test_skill_empty_arg_subcommands_only():
    items = completion_candidates("/skill ", get_registry(), skill_names=["find-skills"])
    assert set(_texts(items)) == {"off", "list", "evolve", "info"}
    for item in items:
        assert item.meta
        assert not item.meta.startswith("subcommand")
    new_items = completion_candidates("/skill evolve ", get_registry(), skill_names=["find-skills"])
    new_cand = next(c for c in new_items if c.text == "new")
    assert new_cand.meta and not new_cand.meta.startswith("subcommand")


def test_model_arg_providers():
    orig = get_locale()
    try:
        set_locale("zh")
        items = completion_candidates("/model qw", get_registry(), providers=["qwen", "deepseek"])
        assert _texts(items) == ["qwen"]
        assert items[0].meta == "模型服务商"
    finally:
        set_locale(orig)


def test_effort_levels():
    items = completion_candidates("/effort m", get_registry())
    assert _texts(items) == ["medium"]


def test_report_and_noarg_usage_hints():
    # /report 参数位：--full + [topic]（非可插入提示）
    rep_cands = completion_candidates("/report ", get_registry())
    assert _texts(rep_cands) == ["--full", "[topic]"]
    assert rep_cands[0].insertable is True
    assert rep_cands[1].insertable is False
    assert completion_candidates("/report t", get_registry()) == []

    # 无参命令仅展示各自 usage 提示（不可插入）
    for cmd in ("/help", "/expert", "/default", "/guide", "/tools"):
        cands = completion_candidates(f"{cmd} ", get_registry())
        assert len(cands) == 1
        assert cands[0].text == cmd
        assert cands[0].insertable is False
    assert "/expand" not in _texts(completion_candidates("/", get_registry(), limit=50))
    assert "/thread" not in _texts(completion_candidates("/", get_registry(), limit=50))
    assert "/thinking" not in _texts(completion_candidates("/", get_registry(), limit=50))


def test_memory_mcp_lang_isolated_completions():
    assert _texts(completion_candidates("/memory ", get_registry())) == [
        "save", "consolidate", "stats", "recall",
    ]
    save_arg = completion_candidates("/memory save ", get_registry())
    assert len(save_arg) == 1 and save_arg[0].text == "[n]" and save_arg[0].insertable is False
    assert completion_candidates("/memory consolidate ", get_registry()) == []
    assert completion_candidates("/memory stats ", get_registry()) == []

    assert _texts(completion_candidates("/mcp ", get_registry())) == ["list", "reload"]
    assert _texts(completion_candidates("/lang ", get_registry())) == ["zh", "en"]
    assert "/remember" not in _texts(completion_candidates("/", get_registry(), limit=50))


def test_rounds_and_window_show_value_hint():
    """spec：/rounds /window 参数位显示取值提示（不强制选中）。"""
    items = completion_candidates("/rounds ", get_registry())
    assert _texts(items) == ["<n>"]
    assert "≥1" in items[0].meta
    assert items[0].insertable is False  # 提示不可插入（TUI Enter 发送 / CLI 跳过）
    items = completion_candidates("/window ", get_registry())
    assert _texts(items) == ["<n>"]
    assert "1000" in items[0].meta
    assert items[0].insertable is False


def test_limit_respected():
    items = completion_candidates("/", get_registry(), limit=3)
    assert len(items) == 3

# ---- 参数位置语义（fix-tui-smoke-issues：参数已填后不再弹候选，切断循环）----

def test_single_arg_commands_no_candidates_after_filled():
    """/model /effort /prompt 参数已填后不再出候选（Tab 接受→Changed 不再弹层）。"""
    # /model deepseek<空格>：参数完成 → 无候选
    assert completion_candidates("/model deepseek ", get_registry(), providers=["deepseek", "openai"]) == []
    # /effort low<空格> → 无候选
    assert completion_candidates("/effort low ", get_registry()) == []
    # /prompt list<空格> → 无候选
    assert completion_candidates("/prompt list ", get_registry()) == []


def test_hint_only_at_empty_arg_position():
    """/rounds /window 的 <n> 提示只在空参数位；已填数字后不再弹。"""
    assert _texts(completion_candidates("/rounds ", get_registry())) == ["<n>"]
    # 输入中（非 trailing）仍显示提示（零增益判定会自动收起浮层）
    assert _texts(completion_candidates("/rounds 1", get_registry())) == ["<n>"]
    # 已填完成（trailing）→ 无候选
    assert completion_candidates("/rounds 10 ", get_registry()) == []
    assert completion_candidates("/window 32000 ", get_registry()) == []


def test_skill_level_progression():
    """/skill 首参身份分流：4 组子命令/名字各归其位。"""
    skills = ["find-skills", "fin-helper"]
    # 空首参位：子命令优先
    assert set(_texts(completion_candidates("/skill ", get_registry(), skill_names=skills))) == {
        "off", "list", "evolve", "info",
    }
    # 前缀输入中：子命令无命中 → skill 名
    assert _texts(completion_candidates("/skill fin", get_registry(), skill_names=skills)) == skills
    # 首参 = off / list → 第二参数位不出 skill 名候选
    assert completion_candidates("/skill off ", get_registry(), skill_names=skills) == []
    assert completion_candidates("/skill list ", get_registry(), skill_names=skills) == []
    # 首参 = evolve → 第二层含 new + skill 名
    assert _texts(completion_candidates("/skill evolve ", get_registry(), skill_names=skills)) == [
        "new", *skills,
    ]
    # 首参 = info → 第二层为 skill 名
    assert _texts(completion_candidates("/skill info ", get_registry(), skill_names=skills)) == skills
    assert _texts(completion_candidates("/skill info fin", get_registry(), skill_names=skills)) == skills
    # 首参 = skill 名（激活式）→ 无第二层（"/skill x x" 重复根因切断点）
    assert completion_candidates("/skill find-skills ", get_registry(), skill_names=skills) == []
    # 带参子命令的名字已填完 → 无候选
    assert completion_candidates("/skill info find-skills ", get_registry(), skill_names=skills) == []
    assert completion_candidates("/skill evolve find-skills ", get_registry(), skill_names=skills) == []


def test_subagent_and_pi_simplified_completions():
    reg = get_registry()
    sub_cands = completion_candidates("/subagent ", reg, expert_mode=True)
    assert _texts(sub_cands) == ["auto", "<n>"]
    assert sub_cands[0].insertable is True
    assert sub_cands[1].insertable is False

    assert _texts(completion_candidates("/subagent a", reg, expert_mode=True)) == ["auto"]
    num_cands = completion_candidates("/subagent 2", reg, expert_mode=True)
    assert _texts(num_cands) == ["<n>"] and num_cands[0].insertable is False
    assert completion_candidates("/subagent 2 ", reg, expert_mode=True) == []
    assert completion_candidates("/subagent other", reg, expert_mode=True) == []

    pi_cands = completion_candidates("/pi ", reg, expert_mode=True)
    assert _texts(pi_cands) == ["<task>"]
    assert pi_cands[0].insertable is False
    assert completion_candidates("/pi ins", reg, expert_mode=True) == []
    assert "install" not in _texts(pi_cands)
