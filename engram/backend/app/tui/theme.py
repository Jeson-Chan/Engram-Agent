"""Engram TUI Industrial Brutalism theme palette (carbon, concrete, safety orange)."""

from __future__ import annotations

from textual.theme import Theme

# ---- Surfaces ----
BG = "#0E0F10"
SURFACE = "#17191C"
SURFACE_ALT = "#202327"
SURFACE_ELEVATED = "#282C32"

# ---- Borders ----
BORDER = "#3A3F47"
BORDER_SUBTLE = "#2A2E33"
BORDER_FOCUS = "#F97316"

# ---- Typography ----
TEXT_PRIMARY = "#F2F2EE"
TEXT_SECONDARY = "#9CA3AF"
TEXT_DIM = "#6B7280"

# ---- Accents ----
ACCENT_ORANGE = "#EA580C"
ACCENT_USER = "#EA580C"
ACCENT_ASSISTANT = "#F2F2EE"
ACCENT_BRAND = "#F97316"
ACCENT_THOUGHT = "#EAB308"
ACCENT_WARN = "#EAB308"
ACCENT_SUCCESS = "#22C55E"
ACCENT_ERROR = "#EF4444"
TOOL_BLUE = "#9CA3AF"

# ---- Semantic marks ----
MARK_WINDOW = "#F2F2EE"
MARK_MODEL = "#F97316"
MARK_MODE = "#9CA3AF"
MARK_MCP = "#EAB308"
MARK_FREE = "#22C55E"

# ---- Memory Panel semantic palette (Industrial Brutalism) ----
MEM_STATUS_ACTIVE = ACCENT_SUCCESS        # #22C55E 绿 — 活跃
MEM_STATUS_CONSOLIDATED = ACCENT_BRAND    # #F97316 安全橙 — 已巩固
MEM_STATUS_FADING = ACCENT_WARN           # #EAB308 琥珀黄 — 衰减中
MEM_STATUS_FORGOTTEN = TEXT_DIM           # #6B7280 灰（+ 删除线）— 已遗忘
MEM_LAYER_HOT = ACCENT_ORANGE             # #EA580C 深橙 — HOT
MEM_LAYER_COLD = TEXT_SECONDARY           # #9CA3AF 灰白 — COLD
MEM_TYPE_EPISODIC = ACCENT_WARN           # #EAB308 情景
MEM_TYPE_SEMANTIC = ACCENT_BRAND          # #F97316 语义
MEM_TYPE_PROCEDURAL = ACCENT_SUCCESS      # #22C55E 程序

# ---- Progress bar ----
BAR_FILL = "#F97316"
BAR_EMPTY = "#2A2E33"
BAR_WARN = "#EF4444"

# ---- Global Textual Theme (zero blue leakage) ----
BRUTALISM_THEME = Theme(
    name="engram-brutalism",
    primary=ACCENT_ORANGE,
    secondary=BORDER,
    accent=ACCENT_BRAND,
    foreground=TEXT_PRIMARY,
    background=BG,
    surface=SURFACE,
    panel=SURFACE_ALT,
    warning=ACCENT_WARN,
    error=ACCENT_ERROR,
    success=ACCENT_SUCCESS,
    dark=True,
    variables={
        "block-cursor-background": ACCENT_BRAND,
        "block-cursor-foreground": BG,
        "input-cursor-background": ACCENT_BRAND,
        "input-selection-background": f"{ACCENT_BRAND} 35%",
        "scrollbar": BORDER,
        "scrollbar-hover": ACCENT_BRAND,
        "scrollbar-active": ACCENT_ORANGE,
        "scrollbar-background": BG,
        "footer-background": SURFACE,
        "button-color-foreground": BG,
    },
)
