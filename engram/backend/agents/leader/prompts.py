from __future__ import annotations

from typing import Any

from engram.backend.agents.prompts import get_prompt_manager


def _build_specialist_routing_section(specialist_registry: Any | None) -> str:
    """条件性注入 <specialist_routing> 段（Bug B 修复，设计文档 46 §4.2）。

    specialist_registry 非空（含至少一个 specialist）时返 routing 段，
    空时返空串（保护 prompt caching：不修改既有 system prompt）。

    段内容含 specialist 列表 + Delegation Principles（按任务类型路由：
    coding → specialist，研究/并行 → subagent，简单 Q&A → 自己做）。
    """
    if specialist_registry is None:
        return ""
    try:
        specialists = specialist_registry.list_specialists()
    except Exception:
        return ""
    if not specialists:
        return ""

    # 构造 specialist 行（每个 specialist 一行，含 delegate_to_<name> tool 名）
    # 注意："subagent" 是 self-copy 研究子代理，不归类为 coding specialist，避免重复列出 delegate_to_subagent
    coding_specialists = [n for n in specialists if n != "subagent"]
    has_subagent = "subagent" in specialists

    specialist_lines = [
        f"- delegate_to_{name}: delegate coding task to {name} specialist"
        for name in coding_specialists
    ]
    if has_subagent:
        specialist_lines.append(
            "- delegate_to_subagent: isolated context + parallel research subtasks (Engram self-copy)"
        )

    principles: list[str] = []
    if coding_specialists:
        preferred = "delegate_to_pi" if "pi" in coding_specialists else f"delegate_to_{coding_specialists[0]}"
        principles.append(
            f"- **coding tasks** (implement features, write/refactor multi-file code, generate runnable scripts, fix bugs/failing tests) → proactively invoke `{preferred}` automatically instead of hand-coding everything directly"
        )
    principles.append(
        "- **research / multi-source gathering / reasoning** → do it yourself (core capability)"
    )
    if has_subagent:
        principles.append(
            "- **multi-way parallel research / complex multi-part decomposition / independent coding subtasks** "
            "→ ONLY spawn `delegate_to_subagent` when the task genuinely benefits from parallel isolated "
            "exploration or splitting into independent subtasks, and emit all independent `delegate_to_subagent` "
            "calls in PARALLEL in a single turn"
        )
    if has_subagent and coding_specialists:
        principles.append(
            "- **merging multi-subagent coding outputs** → always call `verify_subagent_outputs` "
            "(with `test_command` when applicable) before merging or reporting completion; "
            "rely on objective diff, syntax, and test evidence rather than subagent self-reports"
        )
    principles.append("- **simple Q&A / single-file read / single-step lookup** → answer or inspect directly without spawning subagents")

    return f"""
<specialist_routing>
You have the following specialist agents available for delegation:

{chr(10).join(specialist_lines)}

## Delegation Principles（按任务类型路由）

{chr(10).join(principles)}

## When NOT to delegate

- Task is simple (single file edit, quick lookup, direct single-topic question) → do it yourself; NEVER spawn subagents unnecessarily
- No specialist available (all disabled) → do it yourself
- Specialist already failed once → retry with different context or do it yourself
</specialist_routing>
"""


def _build_sandbox_guidance_section(
    sandbox_enabled: bool,
    workspace_mount: str = "",
    local_profile: str = "dev",
) -> str:
    """Conditionally inject <sandbox_guidance> when sandbox tools are enabled."""
    if not sandbox_enabled:
        return ""
    if local_profile == "container":
        if workspace_mount:
            primary = (
                f"- Host-synced project directory (PREFERRED for user deliverables & project files): "
                f"`{workspace_mount}` (directly visible on the host)\n"
                "- Ephemeral scratch workspace: `/mnt/engram/user-data/workspace`\n"
                "- User uploads / artifacts: `/mnt/engram/user-data/uploads`, `/mnt/engram/user-data/outputs`\n"
                "Note: Inside the container, only mounted paths (`/mnt/engram/...`) are accessible on the host; "
                "always write files the user expects locally under `/mnt/engram/project` unless asked otherwise.\n"
            )
        else:
            primary = (
                "- Primary writable workspace: `/mnt/engram/user-data/workspace`\n"
                "- User uploads / deliverables: `/mnt/engram/user-data/uploads`, `/mnt/engram/user-data/outputs`\n"
                "Use virtual paths (`/mnt/engram/...`) with all sandbox tools rather than raw host paths.\n"
            )
    else:
        mount_line = (
            f"- Mounted project directory: `{workspace_mount}` (configured workspace mount)\n"
            if workspace_mount
            else ""
        )
        primary = (
            "- Host dev mode: you can read and write local host absolute paths directly "
            "(e.g. `D:\\...`, `C:\\...`, `/tmp/...`) when the user specifies a local target, "
            "or write project deliverables to `/mnt/engram/project` (if mounted) / `/mnt/engram/user-data/workspace`.\n"
            f"{mount_line}"
            "- Ephemeral / artifact directories: `/mnt/engram/user-data/workspace`, `/mnt/engram/user-data/outputs`\n"
            "(Sensitive credential directories such as `.ssh`, `.aws`, `.gnupg`, system directories remain blocked.)\n"
        )
    return (
        "<sandbox_guidance>\n"
        "You have sandbox filesystem and command tools (`bash`, `read_file`, `write_file`, `list_dir`, `str_replace`, `present_files`).\n"
        f"{primary}"
        "</sandbox_guidance>"
    )


def _build_memory_guidance_section(memory_enabled: bool) -> str:
    """Conditionally inject <memory_guidance> when long-term memory / save_memory is available."""
    if not memory_enabled:
        return ""
    return (
        "<memory_guidance>\n"
        "You have access to the `save_memory` tool for long-term memory persistence. "
        "Invoke `save_memory` proactively when the user explicitly asks you to remember something, "
        "or shares durable facts, preferences, constraints, or reusable workflows worth retaining across sessions.\n"
        "When a `<recalled_memories>` block is injected before a model step, treat those items as recalled background "
        "context from prior turns/sessions (defer to the current user turn if they conflict, and never cite them as external web sources).\n"
        "</memory_guidance>"
    )


def apply_prompt_template(
    expert_mode: bool = False,
    *,
    specialist_registry: Any | None = None,
    skills_enabled: bool = False,
    memory_enabled: bool = False,
    sandbox_enabled: bool = False,
    workspace_mount: str = "",
    local_profile: str = "dev",
    **context: Any,
) -> str:
    """Render the system prompt based on expert_mode flag.

    mode 枚举废弃后改为 expert_mode: bool 参数化：
    - default (expert_mode=False): identity + constraints + decision_guidance
    - expert  (expert_mode=True):  identity + constraints + decision_guidance + mode_expert

    从 PromptManager 加载各段 .md 文件拼装。

    Sections (in order):
    - <identity>            : agent role and capabilities
    - <constraints>         : language, content, format, scope rules
    - <decision_guidance>   : default 模式引导模型自判深度
    - <mode_expert>         : expert 模式追加深度研究策略（仅 expert_mode=True）
    - <specialist_routing>  : specialist 启用时条件注入（Bug B 修复，仅 specialist_registry 非空）
    - <skill_first_principle>: skills 启用时条件注入（F2 改造，仅 skills_enabled=True）
    - <memory_guidance>     : memory/save_memory 启用时条件注入（仅 memory_enabled=True）

    specialist_registry: SpecialistRegistry | None。非空时条件注入 routing 段
    （保护 prompt caching：空时不注入，system prompt 不变）。
    skills_enabled: bool。True 时条件注入 Skill-First Principle 段
    （保护 prompt caching：False 时不注入）。
    memory_enabled: bool。True 时条件注入 save_memory 使用指引。
    """
    pm = get_prompt_manager()
    parts = [
        pm.load("leader", "identity"),
        pm.load("leader", "constraints"),
        pm.load("leader", "decision_guidance"),
    ]
    if expert_mode:
        parts.append(pm.load("leader", "mode_expert"))
    # Bug B 修复：条件注入 specialist routing 段
    routing_section = _build_specialist_routing_section(specialist_registry)
    if routing_section:
        parts.append(routing_section)
    # F2 改造：条件注入 Skill-First Principle 段（skills 启用时）
    if skills_enabled:
        parts.append(pm.load("leader", "skill_first_principle"))
    sandbox_section = _build_sandbox_guidance_section(sandbox_enabled, workspace_mount, local_profile)
    if sandbox_section:
        parts.append(sandbox_section)
    memory_section = _build_memory_guidance_section(memory_enabled)
    if memory_section:
        parts.append(memory_section)
    return "\n\n".join(parts)
