"""补全浮层（command-completion）— TUI 斜杠命令候选列表。

挂载在输入区相邻位置（欢迎页 InputRow / 对话页 InputBox），默认隐藏；
App 在 TextArea.Changed 时计算候选并 show()，↑↓/Tab/Esc 由输入框拦截后
经 App 方法驱动本组件（move / selected / hide）。

实现说明：不用 Static——Textual 8 的 Static.visual 在空内容/重建场景下
``render()`` 可能返回 None 触发 ``get_height`` 崩溃（widget.py:1940）；
这里用裸 Widget 自绘 Rich Text，render() 恒返回非空类型。
"""
from __future__ import annotations

from typing import Any

from rich.text import Text
from textual.widget import Widget

from engram.backend.app.tui import theme


class SuggestionPopup(Widget):
    """候选列表（隐藏态零占位；无候选自动隐藏；支持滚动窗口）。"""

    WINDOW_SIZE = 8

    DEFAULT_CSS = f"""
    SuggestionPopup {{
        height: auto;
        max-height: 12;
        display: none;
        background: {theme.SURFACE};
        border: solid {theme.BORDER};
        color: {theme.TEXT_PRIMARY};
        padding: 0 1;
    }}
    SuggestionPopup.visible {{
        display: block;
    }}
    """

    can_focus = False

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        # 每项规范化成 (text, meta, insertable)：兼容旧的 2 元组调用方。
        self._items: list[tuple[str, str, bool]] = []
        # -1 = 无选中项（列表里全是不可插入的纯提示候选）
        self._index = -1
        self._scroll_offset: int = 0

    def _ensure_visible(self) -> None:
        """Keep ``self._index`` within ``[scroll_offset, scroll_offset + WINDOW_SIZE - 1]``."""
        if not self._items or self._index < 0:
            self._scroll_offset = 0
            return
        if self._index < self._scroll_offset:
            self._scroll_offset = self._index
        elif self._index >= self._scroll_offset + self.WINDOW_SIZE:
            self._scroll_offset = self._index - self.WINDOW_SIZE + 1
        max_offset = max(0, len(self._items) - self.WINDOW_SIZE)
        self._scroll_offset = max(0, min(self._scroll_offset, max_offset))

    # ---- 渲染 ----

    def render(self) -> Text:
        if not self._items:
            return Text("")
        lines: list[Text] = []
        window = self._items[self._scroll_offset : self._scroll_offset + self.WINDOW_SIZE]
        for offset, (text, meta, _insertable) in enumerate(window):
            actual_idx = self._scroll_offset + offset
            is_selected = actual_idx == self._index
            line = Text()
            if is_selected:
                line.append("▶ ", style=f"bold {theme.ACCENT_BRAND}")
                line.append(text, style=f"bold {theme.ACCENT_BRAND}")
            else:
                line.append("  " + text, style=theme.TEXT_PRIMARY)
            if meta:
                line.append(f"  {meta}", style=theme.TEXT_DIM)
            lines.append(line)
        if len(self._items) > self.WINDOW_SIZE:
            pos = (self._index + 1) if self._index >= 0 else (self._scroll_offset + 1)
            lines.append(Text(f"  [{pos}/{len(self._items)}]", style=theme.TEXT_DIM))
        return Text("\n").join(lines)

    # ---- 状态 ----

    @property
    def visible(self) -> bool:
        return bool(self._items)

    @visible.setter
    def visible(self, value: bool | str) -> None:
        if not value:
            self.hide()

    @property
    def selected(self) -> str | None:
        if not self._items or self._index < 0:
            return None
        return self._items[self._index][0]

    @property
    def selected_insertable(self) -> bool:
        """选中项是否可插入输入框（False = 纯展示提示，如 ``<n>``）。"""
        if not self._items or self._index < 0:
            return False
        return self._items[self._index][2]

    # ---- 操作 ----

    def show(self, items: Any, index: int = 0) -> None:
        normalized: list[tuple[str, str, bool]] = []
        for item in list(items):
            if len(item) >= 3:
                normalized.append((item[0], item[1], bool(item[2])))
            else:
                normalized.append((item[0], item[1], True))
        self._items = normalized
        if not self._items:
            self.hide()
            return
        index = max(0, min(index, len(self._items) - 1))
        if not self._items[index][2]:
            # 选中项不可插入 → 默认选中首个可插入项；全为提示则无选中
            index = next(
                (i for i, it in enumerate(self._items) if it[2]),
                -1,
            )
        self._index = index
        self._scroll_offset = 0
        self._ensure_visible()
        self.add_class("visible")
        self.refresh(layout=True)

    def hide(self) -> None:
        self._items = []
        self._index = -1
        self._scroll_offset = 0
        self.remove_class("visible")
        self.refresh(layout=True)

    def move(self, delta: int) -> None:
        insertable = [i for i, it in enumerate(self._items) if it[2]]
        if len(insertable) <= 1:
            return
        if self._index in insertable:
            pos = insertable.index(self._index) + delta
        else:
            pos = 0
        self._index = insertable[max(0, min(len(insertable) - 1, pos))]
        self._ensure_visible()
        self.refresh()
