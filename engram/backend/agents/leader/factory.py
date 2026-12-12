from __future__ import annotations

import os
from typing import Any

from langchain.agents import create_agent
from langchain_core.language_models import BaseChatModel
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool

from engram.backend.agents.agent_tools.available import get_available_tools
from engram.backend.agents.capabilities.registry import CapabilityRegistry
from engram.backend.agents.leader.prompts import apply_prompt_template
from engram.backend.agents.middlewares.dangling_tool_call_middleware import (
    DanglingToolCallMiddleware,
)
from engram.backend.agents.middlewares.evidence_middleware import EvidenceMiddleware
from engram.backend.agents.middlewares.help_request_middleware import (
    HelpRequestMiddleware,
)
from engram.backend.agents.middlewares.loop_detection_middleware import (
    LoopDetectionConfig,
    LoopDetectionMiddleware,
)
from engram.backend.agents.middlewares.stall_detection_middleware import (
    StallDetectionMiddleware,
)
from engram.backend.agents.middlewares.reflection_middleware import (
    LightReflectionStrategy,
    ReflectionMiddleware,
    SufficiencyStrategy,
)
from engram.backend.agents.middlewares.report_middleware import ReportMiddleware
from engram.backend.agents.middlewares.run_journal_middleware import RunJournalMiddleware
from engram.backend.agents.middlewares.system_context_middleware import SystemContextMiddleware
from engram.backend.agents.middlewares.title_middleware import TitleMiddleware
from engram.backend.agents.middlewares.todo_middleware import TodoMiddleware
from engram.backend.agents.middlewares.tool_call_middleware import ToolCallMiddleware
from engram.backend.agents.runtime.checkpointer import get_checkpointer
from engram.backend.agents.state.types import ThreadState


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, ""))
    except (TypeError, ValueError):
        return default


def _make_loop_detection_middleware() -> LoopDetectionMiddleware:
    """搜索过搜熔断开关（env 可调，兼顾"不要循环上限"的历史诉求）。

    - ENGRAM_LOOP_DETECTION_ENABLED=false → 整体关闭
    - ENGRAM_SEARCH_SOFT_LIMIT（默认 12）→ 注入停止搜索提醒
    - ENGRAM_SEARCH_HARD_LIMIT（默认 20）→ 强制收尾
    """
    enabled = os.environ.get("ENGRAM_LOOP_DETECTION_ENABLED", "true").lower() not in {
        "0", "false", "no", "off",
    }
    return LoopDetectionMiddleware(LoopDetectionConfig(
        enabled=enabled,
        per_tool_soft_limit=_env_int("ENGRAM_SEARCH_SOFT_LIMIT", 12),
        per_tool_hard_limit=_env_int("ENGRAM_SEARCH_HARD_LIMIT", 20),
    ))


def _safe_get_specialist_registry(registry: Any) -> Any | None:
    """从 CapabilityRegistry 取 specialist_registry，缺失返 None（不抛 CapabilityMissingError）。

    Bug B 修复：make_lead_agent 调 apply_prompt_template 时传 specialist_registry。
    缺失（multiagent disabled 或无 specialist 注册）时返 None，
    apply_prompt_template 不注入 <specialist_routing> 段（保护 prompt caching）。
    """
    try:
        return registry.get_specialist_registry()
    except Exception:
        return None


def _build_middlewares(
    expert_mode: bool,
    model: BaseChatModel | None = None,
    context_governance: Any = None,
    summarize_model: Any = None,
    sandbox_provider: Any = None,
    artifact_server: Any = None,
    mcp_audit_middleware: Any = None,
    skill_injection_middleware: Any = None,
    skill_metrics_middleware: Any = None,
    orchestration_middleware: Any = None,
    memory_provider: Any = None,
    memory_config: Any = None,
    memory_worker: Any = None,
    default_max_rounds: int = 20,
) -> list:
    """全模式全挂 middleware，参数化控制行为差异。

    default (expert_mode=False): 温和参数——Todo 不强制完成、Reflection 不 jump、
        Report 不自动合成。靠 prompt 引导模型自判深度。
    expert (expert_mode=True): 激进参数——Todo 强制完成、Reflection 充分性 jump、
        Report after_agent 自动合成。

    治理层（context_governance）挂载顺序见 builder.build_governance_middlewares。
    挂载顺序：治理层（公共3 + StrategyMiddleware） → SystemContext → SkillInjection（条件挂）
    → SkillMetrics（条件挂）→ Title → RunJournal → MCP Audit（条件挂）→ Sandbox（条件挂）
    → LoopDetection → ToolCall → Evidence → Todo → Reflection → Report。
    """
    middlewares: list = []
    if context_governance is not None:
        from engram.backend.agents.context_engineering.builder import (
            build_governance_middlewares,
        )

        middlewares.extend(build_governance_middlewares(context_governance, model=model, summarize_model=summarize_model))
    # runtime-knobs：思考强度按会话请求改写（wrap_model_call 替换 request.model）
    from engram.backend.agents.middlewares.runtime_knobs_middleware import (
        RuntimeKnobsMiddleware,
    )
    middlewares.append(RuntimeKnobsMiddleware())
    # real-steer：运行中插话注入（before_model 排空 thread 队列）
    from engram.backend.agents.middlewares.steer_middleware import SteerMiddleware
    from engram.backend.agents.middlewares.steer_queue import get_steer_queues

    middlewares.append(SteerMiddleware(get_steer_queues()))
    middlewares.extend([
        SystemContextMiddleware(),
    ])
    if skill_injection_middleware is not None:
        middlewares.append(skill_injection_middleware)
    if skill_metrics_middleware is not None:
        middlewares.append(skill_metrics_middleware)
    # F3 改造：SkillActivationMiddleware before_model 主动建议相关 skill
    # 参数化挂载：skills 启用且 expert_mode=True 时挂载
    if skill_injection_middleware is not None and expert_mode:
        from engram.backend.agents.middlewares.skill_activation_middleware import (
            SkillActivationMiddleware,
        )
        middlewares.append(SkillActivationMiddleware(expert_mode=expert_mode))
    middlewares.extend([
        TitleMiddleware(),
        RunJournalMiddleware(),
    ])
    if mcp_audit_middleware is not None:
        middlewares.append(mcp_audit_middleware)
    if sandbox_provider is not None:
        from engram.backend.agents.middlewares.sandbox_middleware import (
            SandboxMiddleware,
        )

        from pathlib import Path
        sandbox_root = str(Path.cwd() / ".engram" / "sandbox" / "aio_docker")
        middlewares.append(SandboxMiddleware(
            provider=sandbox_provider,
            artifact_server=artifact_server,
            sandbox_root=sandbox_root,
        ))
    # L4 Memory: Sandbox 后,HelpRequest/ToolCall 前(记忆引用 sandbox 结果,不进 tool pairing)
    if memory_provider is not None:
        from engram.backend.agents.middlewares.memory_recall_middleware import MemoryMiddleware

        middlewares.append(MemoryMiddleware(
            memory_provider=memory_provider,
            enable_recall=memory_config.enable_recall if memory_config else True,
            enable_extract=memory_config.enable_extract if memory_config else False,
            token_budget=memory_config.token_budget if memory_config else 2000,
        ))
    # L5 Memory Consolidation: MemoryMiddleware 后(HelpRequest 前)
    if memory_worker is not None:
        phase2 = getattr(memory_config, "phase2", None) if memory_config is not None else None
        phase2_enabled = bool(phase2.get("enabled", False)) if isinstance(phase2, dict) else False
        if memory_config is None or phase2_enabled:
            from engram.backend.agents.middlewares.memory_consolidation_middleware import (
                MemoryConsolidationMiddleware,
            )
            trigger_n = (
                phase2.get("trigger_every_n_turns", 3)
                if isinstance(phase2, dict) else 3
            )
            middlewares.append(MemoryConsolidationMiddleware(
                worker=memory_worker,
                trigger_every_n_turns=trigger_n,
            ))
    from engram.backend.agents.middlewares.round_budget_middleware import (
        RoundBudgetMiddleware,
    )
    middlewares.append(RoundBudgetMiddleware(default_max_rounds=default_max_rounds))
    middlewares.extend([
        HelpRequestMiddleware(),
        DanglingToolCallMiddleware(),
        # 2026-11-20 恢复：线上出现 60 次 web_search 的深挖型死循环（每次查询词不同，
        # 同参检测抓不到）。现为两层保护：同参重复 ≥3 + 搜索类工具单 run 过搜预算
        # （soft=12 提醒 / hard=20 强制收尾）。只约束搜索工具，不动 bash 等长任务工具。
        _make_loop_detection_middleware(),
        ToolCallMiddleware(),
    ])
    if orchestration_middleware is not None:
        middlewares.append(orchestration_middleware)
    middlewares.extend([
        EvidenceMiddleware(),
        StallDetectionMiddleware(),
        TodoMiddleware(enforce_completion=expert_mode),
        ReflectionMiddleware(
            strategy=SufficiencyStrategy(llm=model) if expert_mode else LightReflectionStrategy(),
            llm=model,
        ),
    ])
    if model is not None:
        middlewares.append(ReportMiddleware(model, auto_synthesize=expert_mode))
    return middlewares


def _resolve_workspace_mount_target(sandbox_provider: Any) -> str:
    """Resolve the mounted project container path (customizable via ENGRAM_SANDBOX_WORKSPACE_MOUNT_TARGET)."""
    mappings = getattr(sandbox_provider, "_path_mappings", None) or ()
    for m in mappings:
        cpath = str(getattr(m, "container_path", "") or "")
        if cpath == "/mnt/engram/project":
            return cpath
    for m in mappings:
        cpath = str(getattr(m, "container_path", "") or "")
        if cpath and not cpath.startswith("/mnt/engram/user-data") and cpath != "/mnt/engram/skills":
            return cpath
    return ""


def make_lead_agent(
    expert_mode: bool = False,
    capability_registry: CapabilityRegistry | None = None,
    middleware_manager: Any = None,
    runnable_config: RunnableConfig | None = None,
    context_governance: Any = None,
    sandbox_provider: Any = None,
    artifact_server: Any = None,
    mcp_audit_middleware: Any = None,
    skill_injection_middleware: Any = None,
    skill_metrics_middleware: Any = None,
    specialist_tools: list[BaseTool] | None = None,
    orchestration_middleware: Any = None,
    memory_provider: Any = None,
    memory_config: Any = None,
    memory_worker: Any = None,
    checkpointer: Any = None,
) -> Any:
    """App-layer factory: expert_flag 参数化装配 graph。

    - middleware: _build_middlewares(expert_mode) 全挂参数化
    - tools: get_available_tools(groups=...) 按 expert 选 core / core+deferred
    - system_prompt: apply_prompt_template(expert_mode, specialist_registry=...)
      — specialist_registry 非空时条件注入 <specialist_routing> 段（Bug B 修复）
    - checkpointer: get_checkpointer() 单例，thread_id 跨轮 + 跨模式保留 state
      — 显式传 checkpointer 时覆盖之

    subagent 事件循环 bug 修复：delegate_to_subagent 经 LeaderAgent.invoke
    的 asyncio.run() 在新循环跑子 agent graph；全局单例 AsyncPostgresSaver
    （网关 lifespan 在主循环上预装）的连接池/TTL Event 绑定主循环，
    跨循环 await → "bound to a different event loop" SpecialistCrashError。
    子 agent 本就 isolated-context 跑完即弃 → bootstrap 注入 InMemorySaver。

    Registry MUST store BaseChatModel / BaseTool instances directly.
    """
    from engram.backend.agents.leader.agent import LeaderAgent

    if runnable_config is not None and "configurable" in runnable_config:
        registry = runnable_config["configurable"].get("capability_registry")
    else:
        registry = capability_registry
        runnable_config = {"configurable": {"expert_mode": expert_mode, "capability_registry": registry}}

    if registry is None:
        raise ValueError("capability_registry is required (in configurable or as param)")

    configurable = runnable_config.get("configurable", {})
    # runnable_config 透传的 expert_mode 优先，否则用参数
    resolved_expert = bool(configurable.get("expert_mode", expert_mode))

    model = registry.get_model("researcher")

    # summarize_model 独立取：config.params.summarize_model 配名 → registry 取独立 model；否则 None（fallback research model）
    summarize_model = None
    if context_governance is not None:
        sm_name = (getattr(context_governance, "params", None) or {}).get("summarize_model")
        if sm_name:
            try:
                summarize_model = registry.get_model(sm_name)
            except Exception:
                summarize_model = None

    # tool groups: default=core, expert=core+deferred
    # 以当前 capability_registry.tools 为首要来源（确保热重载移除的旧工具不复活、
    # 且同名工具不重复）；再补齐当前模式所需的 builtin group 工具。
    groups = ["core", "deferred"] if resolved_expert else ["core"]
    tools: list[BaseTool] = []
    seen_names: set[str] = set()
    for tool in registry.tools.values():
        if isinstance(tool, BaseTool) and tool.name not in seen_names:
            seen_names.add(tool.name)
            tools.append(tool)
    for tool in get_available_tools(groups=groups):
        if isinstance(tool, BaseTool) and tool.name not in seen_names:
            seen_names.add(tool.name)
            tools.append(tool)
    # multiagent specialist tools：expert 挂载全部 specialist；默认模式自动开放 delegate_to_pi 以支持编码任务自动触发
    if specialist_tools:
        for tool in specialist_tools:
            if not resolved_expert and getattr(tool, "name", None) != "delegate_to_pi":
                continue
            if isinstance(tool, BaseTool) and tool.name not in seen_names:
                seen_names.add(tool.name)
                tools.append(tool)
    if memory_provider is not None and "save_memory" not in seen_names:
        from engram.backend.agents.agent_tools.builtin.save_memory import (
            make_save_memory_tool,
        )

        save_mem_tool = make_save_memory_tool(memory_provider)
        seen_names.add(save_mem_tool.name)
        tools.append(save_mem_tool)

    raw_max_rounds = configurable.get("max_loop_steps")
    default_max_rounds = (
        int(raw_max_rounds)
        if isinstance(raw_max_rounds, int) and not isinstance(raw_max_rounds, bool) and raw_max_rounds >= 1
        else 20
    )

    full_spec_reg = _safe_get_specialist_registry(registry)
    prompt_spec_reg = full_spec_reg if resolved_expert else None
    if not resolved_expert and full_spec_reg is not None and "pi" in full_spec_reg:
        from engram.backend.agents.multiagent.registry import SpecialistRegistry

        pi_only_reg = SpecialistRegistry()
        pi_only_reg.register(full_spec_reg.get("pi"))
        prompt_spec_reg = pi_only_reg

    return LeaderAgent(
        graph=create_agent(
            model=model,
            tools=tools or None,
            middleware=_build_middlewares(
                resolved_expert,
                model,
                context_governance,
                summarize_model,
                sandbox_provider,
                artifact_server,
                mcp_audit_middleware,
                skill_injection_middleware,
                skill_metrics_middleware,
                orchestration_middleware,
                memory_provider,
                memory_config,
                memory_worker,
                default_max_rounds=default_max_rounds,
            ),
            system_prompt=apply_prompt_template(
                expert_mode=resolved_expert,
                specialist_registry=prompt_spec_reg,
                skills_enabled=skill_injection_middleware is not None,
                memory_enabled=(memory_provider is not None or "save_memory" in seen_names),
                sandbox_enabled=sandbox_provider is not None,
                workspace_mount=_resolve_workspace_mount_target(sandbox_provider),
                local_profile=(
                    getattr(sandbox_provider, "_local_profile", "dev")
                    if getattr(sandbox_provider, "_local_profile", None) in ("dev", "container")
                    else "dev"
                ),
            ),
            state_schema=ThreadState,
            checkpointer=checkpointer if checkpointer is not None else get_checkpointer(),
        ),
        capability_registry=registry,
    )


def make_subagent_agent(
    *,
    capability_registry: CapabilityRegistry,
    context_governance: Any = None,
    sandbox_provider: Any = None,
    mcp_audit_middleware: Any = None,
    orchestration_middleware: Any = None,
    checkpointer: Any = None,
    default_max_rounds: int = 20,
) -> Any:
    """Lightweight leaf subagent factory (no Todo/Reflection/Report/Memory/SkillActivation bloat).

    - Mounts SandboxMiddleware(owns_sandbox=False) so leaf subagents NEVER release
      the shared thread sandbox while sibling subagents or Lead are running.
    - Excludes TodoMiddleware, ReflectionMiddleware, ReportMiddleware, TitleMiddleware,
      RunJournalMiddleware, SkillActivationMiddleware, and MemoryMiddleware.
    """
    from langgraph.checkpoint.memory import InMemorySaver

    from engram.backend.agents.leader.agent import LeaderAgent
    from engram.backend.agents.leader.prompts import (
        _build_sandbox_guidance_section,
        _build_specialist_routing_section,
    )
    from engram.backend.agents.middlewares.round_budget_middleware import (
        RoundBudgetMiddleware,
    )
    from engram.backend.agents.middlewares.runtime_knobs_middleware import (
        RuntimeKnobsMiddleware,
    )

    model = capability_registry.get_model("researcher")
    tools: list[BaseTool] = [
        tool
        for tool in (capability_registry.tools or {}).values()
        if isinstance(tool, BaseTool)
    ]

    middlewares: list[Any] = []
    if context_governance is not None:
        from engram.backend.agents.context_engineering.builder import (
            build_governance_middlewares,
        )

        middlewares.extend(build_governance_middlewares(context_governance, model=model))
    middlewares.extend([
        RuntimeKnobsMiddleware(),
        SystemContextMiddleware(),
    ])
    if mcp_audit_middleware is not None:
        middlewares.append(mcp_audit_middleware)
    if sandbox_provider is not None:
        from pathlib import Path

        from engram.backend.agents.middlewares.sandbox_middleware import SandboxMiddleware

        sandbox_root = str(Path.cwd() / ".engram" / "sandbox" / "aio_docker")
        middlewares.append(
            SandboxMiddleware(
                provider=sandbox_provider,
                artifact_server=None,
                sandbox_root=sandbox_root,
                owns_sandbox=False,
            )
        )
    middlewares.extend([
        RoundBudgetMiddleware(default_max_rounds=default_max_rounds),
        DanglingToolCallMiddleware(),
        _make_loop_detection_middleware(),
        ToolCallMiddleware(),
    ])
    if orchestration_middleware is not None:
        middlewares.append(orchestration_middleware)

    prompt_parts = [
        (
            "<identity>\n"
            "You are a focused leaf subagent executing an assigned subtask inside an isolated context.\n"
            "Complete the assigned goal directly using your available tools and return a concise, "
            "evidence-backed summary.\n"
            "</identity>"
        )
    ]
    workspace_mount = _resolve_workspace_mount_target(sandbox_provider)
    sb_profile = (
        getattr(sandbox_provider, "_local_profile", "dev")
        if getattr(sandbox_provider, "_local_profile", None) in ("dev", "container")
        else "dev"
    )
    sb_section = _build_sandbox_guidance_section(
        sandbox_provider is not None, workspace_mount, sb_profile
    )
    if sb_section:
        prompt_parts.append(sb_section)
    sub_spec_reg = _safe_get_specialist_registry(capability_registry)
    routing_section = _build_specialist_routing_section(sub_spec_reg)
    if routing_section:
        prompt_parts.append(routing_section)

    return LeaderAgent(
        graph=create_agent(
            model=model,
            tools=tools or None,
            middleware=middlewares,
            system_prompt="\n\n".join(prompt_parts),
            state_schema=ThreadState,
            checkpointer=checkpointer if checkpointer is not None else InMemorySaver(),
        ),
        capability_registry=capability_registry,
    )
