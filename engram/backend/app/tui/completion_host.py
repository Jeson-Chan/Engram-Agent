"""CompletionHost — TUI 斜杠命令补全的宿主逻辑（command-completion）。

EngramTUI 与测试宿主共用本 mixin：负责
- TextArea.Changed → 计算候选 → 刷新相邻 SuggestionPopup
- 浮层可见时消费 ↑↓/Tab/Esc（completion_key）
- Tab 接受候选：替换当前词并补尾随空格、移动光标

宿主需提供：``_skill_names() -> list[str]``、``_provider_names() -> list[str]``，
并在 compose 中挂载 SuggestionPopup（id 映射见 COMPLETION_POPUPS）。
"""
from __future__ import annotations

from typing import Any

from engram.backend.app.cli.command_completer import completion_candidates
from engram.backend.app.cli.commands import get_registry
from engram.backend.app.tui.suggestion_popup import SuggestionPopup


class CompletionHost:
    """App 侧补全 mixin（方法依赖 Textual App 的 query_one）。"""

    COMPLETION_POPUPS = {
        "welcome-input": "#welcome-completion",
        "conv-input": "#conv-completion",
    }

    # ---- 宿主数据源（子类覆盖）----

    def _skill_names(self) -> list[str]:  # pragma: no cover - 子类实现
        return []

    def _provider_names(self) -> list[str]:  # pragma: no cover - 子类实现
        return []

    # ---- 内部 ----

    def _completion_popup(self, text_area: Any) -> SuggestionPopup | None:
        selector = self.COMPLETION_POPUPS.get(getattr(text_area, "id", "") or "")
        if selector is None:
            return None
        try:
            return self.query_one(selector, SuggestionPopup)  # type: ignore[attr-defined]
        except Exception:
            return None

    def _completion_items(self, text_area: Any) -> list[tuple[str, str, bool]]:
        """候选三元组 ``(text, meta, insertable)``——insertable=False 是
        ``/rounds``、``/window`` 的 ``<n>`` 纯展示提示，不可写进输入框。"""
        try:
            row, col = text_area.cursor_location
            line = text_area.document.get_line(row)
        except Exception:
            return []
        cli_state = getattr(self, "cli_state", None)
        expert_mode = (cli_state.get("mode") == "expert") if isinstance(cli_state, dict) else None
        candidates = completion_candidates(
            line[:col],
            get_registry(),
            skill_names=self._skill_names(),
            providers=self._provider_names(),
            limit=50,
            expert_mode=expert_mode,
        )
        return [(c.text, c.meta, c.insertable) for c in candidates]

    # ---- 公共入口 ----

    def on_text_area_changed(self, event: Any) -> None:
        """输入变化 → 重算候选并刷新浮层。"""
        self._refresh_completions(event.text_area)

    def _current_word(self, text_area: Any) -> str | None:
        """光标前的当前词（与 _accept_completion 同一取词口径）。"""
        try:
            row, col = text_area.cursor_location
            line = text_area.document.get_line(row)
        except Exception:
            return None
        before = line[:col]
        start = max(before.rfind(" "), before.rfind("\t")) + 1
        return before[start:]

    @staticmethod
    def _same_word(candidate: str | None, word: str | None) -> bool:
        """零增益判定口径：大小写不敏感地完整相等。

        大小写不敏感与命令派发一致（``/HELP`` 是合法命令）；完整性保证
        ``/ro`` vs ``/rounds`` 仍算真补全。比较用候选原文，不含补全协议
        追加的尾随空格。
        """
        if not candidate or word is None:
            return False
        return word.lower() == candidate.lower()

    def _is_zero_gain(self, text_area: Any, popup: Any) -> bool:
        """补全零增益：可插入的选中项与当前词相等（补全只剩加尾随空格）。

        纯提示候选（``<n>``）不参与零增益——它们本就不可插入。
        """
        if not popup.selected_insertable:
            return False
        return self._same_word(popup.selected, self._current_word(text_area))

    def _refresh_completions(self, text_area: Any) -> None:
        popup = self._completion_popup(text_area)
        if popup is None:
            return
        items = self._completion_items(text_area)
        if not items:
            popup.hide()
            return
        # 零增益（唯一可插入候选 == 当前词，列表无信息量）→ 自动收起，
        # 不挡在 Enter 发送路径上（D2）。必须用本次新算出的候选比较：
        # 之前用 popup.selected，浮层此前隐藏时它恒为 None，粘贴/插入/
        # 退格到完整命令的路径会漏判、浮层显示零增益列表。
        if len(items) == 1 and items[0][2] and self._same_word(
            items[0][0], self._current_word(text_area),
        ):
            popup.hide()
            return
        popup.show(items)

    def completion_key(self, text_area: Any, key: str) -> bool:
        """浮层可见时消费 ↑↓/Tab/Enter/Esc；返回是否已处理（False = 交还）。

        spec command-completion：「Tab 或 Enter 补全选中项」——Enter 在浮层
        打开时补全而非发送（发送是浮层关闭后的行为）。
        零增益例外（fix-enter-completion-blocking）：可插入的选中项与当前词
        相同（补全只剩加尾随空格，无信息量）时 Enter 不被消费，交还输入框
        按正常 Enter 语义发送。Tab 是明确的补全意图键，不加此例外（D3）——
        零增益浮层收起后，Tab 由 ``_complete_collapsed_zero_gain`` 补尾随
        空格，保持补全语义不随浮层开合而变。
        纯提示候选（``<n>``）不可插入：Enter 放行为发送，Tab 消费但不改写。
        """
        popup = self._completion_popup(text_area)
        if popup is None:
            return False
        if not popup.visible:
            # 浮层因零增益自动收起，Tab 仍走补全（补尾随空格）。
            if key == "tab":
                return self._complete_collapsed_zero_gain(text_area)
            return False
        if key == "up":
            popup.move(-1)
            return True
        if key == "down":
            popup.move(1)
            return True
        if key == "enter":
            # 纯提示或无选中项 / 零增益：都不消费，交还发送路径。
            if not popup.selected_insertable or self._is_zero_gain(text_area, popup):
                return False
            self._accept_completion(text_area, popup)
            return True
        if key == "tab":
            if not popup.selected_insertable:
                # 提示候选无补全语义；消费掉避免 TextArea 插入缩进。
                return True
            self._accept_completion(text_area, popup)
            return True
        if key == "escape":
            popup.hide()
            return True
        return False

    def _complete_collapsed_zero_gain(self, text_area: Any) -> bool:
        """零增益浮层收起后的 Tab：唯一可插入候选 == 当前词时补尾随空格。"""
        items = self._completion_items(text_area)
        if len(items) != 1 or not items[0][2]:
            return False
        if not self._same_word(items[0][0], self._current_word(text_area)):
            return False
        self._insert_completion(text_area, items[0][0])
        return True

    def _accept_completion(self, text_area: Any, popup: SuggestionPopup) -> None:
        item = popup.selected
        if item and popup.selected_insertable:
            self._insert_completion(text_area, item)
        popup.hide()

    def _insert_completion(self, text_area: Any, item: str) -> None:
        """用候选替换光标前的当前词，并补尾随空格、移动光标。"""
        try:
            row, col = text_area.cursor_location
            line = text_area.document.get_line(row)
        except Exception:
            return
        before = line[:col]
        start = max(before.rfind(" "), before.rfind("\t")) + 1
        insert = item if item.endswith(" ") else item + " "
        text_area.replace(insert, (row, start), (row, col))
        text_area.move_cursor((row, start + len(insert)))
