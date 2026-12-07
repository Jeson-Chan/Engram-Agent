from __future__ import annotations

from types import SimpleNamespace

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from engram.backend.agents.leader.factory import _build_middlewares
from engram.backend.agents.middlewares.skill_activation_middleware import (
    SkillActivationMiddleware,
)
from engram.backend.agents.middlewares.skill_injection_middleware import (
    SkillInjectionMiddleware,
)
from engram.backend.agents.skill.selector import SkillSelector
from engram.backend.agents.skill.types import SkillRecord


def _rec(skill_id: str, name: str, description: str = "desc") -> SkillRecord:
    return SkillRecord(
        skill_id=skill_id,
        name=name,
        path=f"/tmp/{name}/SKILL.md",
        content_hash="h",
        description=description,
    )


class _FakeStore:
    def __init__(self, records: list[SkillRecord]) -> None:
        self._records = {r.skill_id: r for r in records}
        self.selections: list[str] = []

    def list_active(self) -> list[SkillRecord]:
        return [r for r in self._records.values() if r.is_active]

    def get_active(self, name: str) -> SkillRecord | None:
        return next((r for r in self._records.values() if r.name == name and r.is_active), None)

    def record_selection(self, skill_id: str) -> None:
        self.selections.append(skill_id)


class _RecordingLLM:
    def __init__(self, content: str) -> None:
        self.content = content
        self.calls: list[str] = []

    def invoke(self, messages, **kwargs):
        self.calls.append(messages[0].content)
        return SimpleNamespace(content=self.content)


def test_selector_conservative_no_auto_inject_without_llm_or_blank_or_disabled() -> None:
    store = _FakeStore([_rec("a", "skill-a"), _rec("b", "skill-b")])
    llm = _RecordingLLM('{"skills": ["a"]}')
    sel = SkillSelector(store, llm=llm, max_skills=3)

    # auto_select=False -> overrides only
    assert sel.select_for_task("do task", auto_select=False) == []
    assert [r.skill_id for r in sel.select_for_task("do task", overrides=["skill-b"], auto_select=False)] == ["b"]
    assert llm.calls == []

    # blank task -> overrides only
    assert sel.select_for_task("   ") == []
    assert llm.calls == []

    # no llm -> overrides only (no top-3 fallback)
    sel_no_llm = SkillSelector(store, llm=None, max_skills=3)
    assert sel_no_llm.select_for_task("do task") == []
    assert [r.skill_id for r in sel_no_llm.select_for_task("do task", overrides=["skill-a"])] == ["a"]


def test_selector_calls_llm_even_when_few_candidates_and_respects_empty_json() -> None:
    store = _FakeStore([_rec("a", "skill-a", "specialized skill")])
    llm = _RecordingLLM('{"skills": []}')
    sel = SkillSelector(store, llm=llm, max_skills=3)

    res = sel.select_for_task("hello, how are you?")
    assert res == []
    assert len(llm.calls) == 1
    assert '如果任务是普通闲聊、简单问答、或目录中没有直接强相关的专用技能，请返回 {"skills": []}，宁缺毋滥。' in llm.calls[0]


def test_selector_llm_failure_returns_only_forced_overrides() -> None:
    store = _FakeStore([_rec("a", "skill-a"), _rec("b", "skill-b")])
    llm = _RecordingLLM("not valid json")
    sel = SkillSelector(store, llm=llm, max_skills=3)

    assert sel.select_for_task("task") == []
    res = sel.select_for_task("task", overrides=["skill-b"])
    assert [r.skill_id for r in res] == ["b"]


def test_injection_middleware_deduplicates_per_run_id_and_respects_expert_mode(tmp_path) -> None:
    p = tmp_path / "skill-a" / "SKILL.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("---\nname: skill-a\ndescription: d\n---\nbody", encoding="utf-8")

    rec = SkillRecord(skill_id="a", name="skill-a", path=str(p), content_hash="h")
    store = _FakeStore([rec])
    calls: list[dict] = []

    class _SpySelector:
        def __init__(self, to_return: list[SkillRecord]) -> None:
            self._to_return = to_return

        def select_for_task(self, task: str, overrides=None, *, auto_select: bool = True):
            calls.append({"task": task, "overrides": overrides, "auto_select": auto_select})
            return self._to_return if auto_select or overrides else []

    # Empty selection with run_id stamps _skill_selected_run_id and skips repeat calls
    mw_empty = SkillInjectionMiddleware(store, _SpySelector([]))
    rt = SimpleNamespace(context={"run_id": "run-1", "expert_mode": False})
    first = mw_empty.before_model({"user_input": "hi", "metadata": {}}, rt)
    assert first == {"metadata": {"_skill_selected_run_id": "run-1"}}
    assert calls[-1]["auto_select"] is False

    second = mw_empty.before_model({"user_input": "hi", "metadata": first["metadata"]}, rt)
    assert second is None
    assert len(calls) == 1

    # Non-empty selection also stamps _skill_selected_run_id
    calls.clear()
    mw_hit = SkillInjectionMiddleware(store, _SpySelector([rec]))
    rt_expert = SimpleNamespace(context={"run_id": "run-2", "expert_mode": True})
    hit = mw_hit.before_model({"user_input": "deep task", "metadata": {}}, rt_expert)
    assert hit is not None
    assert hit["metadata"]["_skill_selected_run_id"] == "run-2"
    assert calls[-1]["auto_select"] is True
    assert mw_hit.before_model({"user_input": "deep task", "metadata": hit["metadata"]}, rt_expert) is None
    assert len(calls) == 1


def test_skill_activation_middleware_word_boundaries_human_only_and_expert_mode() -> None:
    mw_default = SkillActivationMiddleware(expert_mode=False)
    assert mw_default.before_model(
        {"messages": [HumanMessage(content="review this github pr")]},
        SimpleNamespace(context={}),
    ) is None

    mw_expert = SkillActivationMiddleware(expert_mode=True)
    # Runtime expert_mode=False overrides constructor
    assert mw_expert.before_model(
        {"messages": [HumanMessage(content="review this github pr")]},
        SimpleNamespace(context={"expert_mode": False}),
    ) is None

    # Non-HumanMessage and named injected HumanMessages are ignored
    for msg in (
        AIMessage(content="let's debug this frontend ui"),
        ToolMessage(content="frontend react error", tool_call_id="tc1"),
        HumanMessage(name="memory_recall", content="frontend react memory"),
    ):
        assert mw_expert.before_model({"messages": [msg]}, SimpleNamespace(context={"expert_mode": True})) is None

    # False-positive substring matches eliminated
    for benign in (
        "please write a prompt for me",
        "explain how to build a query",
    ):
        assert mw_expert.before_model(
            {"messages": [HumanMessage(content=benign)]},
            SimpleNamespace(context={"expert_mode": True}),
        ) is None

    # True word-boundary match succeeds
    matched = mw_expert.before_model(
        {"messages": [HumanMessage(content="review this pr and frontend ui")]},
        SimpleNamespace(context={"expert_mode": True}),
    )
    assert matched is not None
    skills = {item["skill"] for item in matched["skill_suggestion"]}
    assert "github-pr-workflow" in skills
    assert "frontend-design" in skills


def test_factory_mounts_skill_activation_only_in_expert_mode() -> None:
    fake_inj = object()
    mws_default = _build_middlewares(expert_mode=False, skill_injection_middleware=fake_inj)
    assert not any(isinstance(m, SkillActivationMiddleware) for m in mws_default)

    mws_expert = _build_middlewares(expert_mode=True, skill_injection_middleware=fake_inj)
    act = [m for m in mws_expert if isinstance(m, SkillActivationMiddleware)]
    assert len(act) == 1
    assert act[0]._expert_mode is True
