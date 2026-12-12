"""客户端视图模型 — Web/TUI 共用的只读序列化层。

设计依据（OpenSpec change web-tui-research-workbench，design.md 决策 3）：
内部 dataclass（SessionRecord / MemoryTrace / RunEvent / BaseMessage）不直接
暴露给前端；本模块把它们归一化为稳定契约：

- SessionSummary：会话摘要（列表/详情）
- MessageView：历史消息（回放对话界面）
- MemoryTraceView：记忆条目（Memory Explorer）
- RunEventView：Run 时间线事件
- RuntimeStatus：客户端状态（模型/能力可用性）

INVARIANT:
- 时间字段一律 ISO-8601 字符串（缺失时 None，不猜测）
- 枚举一律取 value 字符串（"episodic"/"semantic"/"procedural"），不传枚举对象
- 所有模型可 model_dump() 直接 JSON 序列化
- 不含密钥/内部存储键格式
"""

from __future__ import annotations

import logging
import shutil
from typing import Any, Protocol

from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from pydantic import BaseModel, Field

from engram.backend.agents.memory.schema import MemoryTrace

logger = logging.getLogger(__name__)


def _iso_or_none(value: Any) -> str | None:
    """时间值 → ISO 字符串；None/非数值返回 None（不猜测）。"""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        from datetime import datetime, timezone

        return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
    return None


class SessionSummary(BaseModel):
    """会话摘要（Web 会话栏 / TUI 会话列表共用）。"""

    session_id: str
    thread_id: str
    title: str
    user_id: str
    created_at: str | None = None
    updated_at: str | None = None
    message_count: int = 0
    memory_count: int = 0
    last_run_status: str | None = None


class MessageView(BaseModel):
    """历史消息（checkpointer 回放；顺序由调用方保证）。"""

    role: str
    content: str
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    msg_id: str | None = None
    created_at: str | None = None


FADING_STRENGTH_THRESHOLD = 0.35


def derive_memory_status(trace: Any) -> str:
    """Derive lifecycle status: forgotten > consolidated > fading > active."""
    metadata: dict = getattr(trace, "metadata", None) or {}
    if bool(metadata.get("forgotten", False)):
        return "forgotten"
    consolidated_from = metadata.get("consolidated_from")
    if consolidated_from is not None and (
        not isinstance(consolidated_from, (list, tuple, set)) or len(consolidated_from) > 0
    ):
        return "consolidated"
    if float(getattr(trace, "strength", 0.0) or 0.0) < FADING_STRENGTH_THRESHOLD:
        return "fading"
    return "active"


class MemoryTraceView(BaseModel):
    """记忆条目（Memory Explorer / 召回提示展开共用）。"""

    id: str
    content: str
    type: str
    strength: float
    decay_rate: float
    access_count: int
    source: str | None = None
    created_at: str | None = None
    last_accessed: str | None = None
    forgotten: bool = False
    layer: str | None = None  # "hot" | "cold" | None（未知）
    status: str = "active"  # "active" | "consolidated" | "fading" | "forgotten"
    consolidated: bool = False
    consolidated_from_count: int = 0
    importance: float = 0.5


class RunEventView(BaseModel):
    """Run 时间线事件（Inspector）。"""

    event_id: str
    event_type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: str | None = None


class RuntimeStatus(BaseModel):
    """客户端状态：模型/模式与已加载能力；绝不含密钥。"""

    model: str | None = None
    provider: str | None = None
    mode: str | None = None  # "expert" | "lightweight"
    deployment: str | None = None  # "docker" | "venv"（后端启动方式；绝不含密钥）
    skills: list[dict[str, Any]] = Field(default_factory=list)
    mcp: list[dict[str, Any]] = Field(default_factory=list)
    sandbox: dict[str, Any] = Field(default_factory=dict)
    # web-config-surface：模型/模式选择器的候选（可用 provider；不含密钥）
    models: list[dict[str, Any]] = Field(default_factory=list)
    # Phase 4 客户端初始化所需只读运行时元数据（向后兼容增量字段）
    context_window: int = 128000
    mcp_tool_count: int = 0
    tools: list[dict[str, Any]] = Field(default_factory=list)
    startup_warnings: list[str] = Field(default_factory=list)
    default_max_loop_steps: int = 20
    reasoning_effort_supported: bool | None = None
    multiagent: dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# 序列化函数（内部对象 → 视图模型）
# ---------------------------------------------------------------------------


def session_summary_from(
    record: Any,
    *,
    title: str | None = None,
    updated_at: Any = None,
    message_count: int = 0,
    memory_count: int = 0,
    last_run_status: str | None = None,
) -> SessionSummary:
    """SessionRecord（或鸭子类型同构对象）→ SessionSummary。

    title 缺省取 metadata.title 或 "Session {session_id 前 8 位}"。
    """
    metadata: dict = getattr(record, "metadata", None) or {}
    sid = str(getattr(record, "session_id", ""))
    return SessionSummary(
        session_id=sid,
        thread_id=str(getattr(record, "thread_id", "")),
        title=title or str(metadata.get("title") or f"Session {sid[:8]}"),
        user_id=str(getattr(record, "user_id", "default-user")),
        created_at=_iso_or_none(getattr(record, "created_at", None)),
        updated_at=_iso_or_none(updated_at),
        message_count=message_count,
        memory_count=memory_count,
        last_run_status=last_run_status,
    )


_HIDDEN_MESSAGE_NAMES: frozenset[str] = frozenset({
    "memory_recall",
    "stall_detection",
    "loop_detection",
    "reflection",
    "todo_reminder",
    "tool_call_guidance",
    "skill_activation",
})


def is_ui_visible_message(msg: BaseMessage) -> bool:
    """Return False for internal middleware-injected HumanMessages hidden from UI."""
    kwargs = getattr(msg, "additional_kwargs", None)
    if isinstance(kwargs, dict) and kwargs.get("hide_from_ui"):
        return False
    name = getattr(msg, "name", None)
    return not (isinstance(name, str) and name in _HIDDEN_MESSAGE_NAMES)


def message_view_from(msg: BaseMessage) -> MessageView:
    """LangChain message → MessageView（role 取小写类名前缀）。"""
    role = msg.__class__.__name__.lower().removesuffix("chunk").removesuffix("message")
    if isinstance(msg, ToolMessage):
        role = "tool"
    tool_calls: list[dict[str, Any]] = []
    if isinstance(msg, AIMessage):
        for tc in msg.tool_calls or []:
            tool_calls.append({
                "name": str(tc.get("name", "")),
                "args": tc.get("args") or {},
                "id": tc.get("id"),
            })
    content = msg.content if isinstance(msg.content, str) else str(msg.content)
    response_meta = getattr(msg, "response_metadata", None) or {}
    return MessageView(
        role=role,
        content=content,
        tool_calls=tool_calls,
        msg_id=getattr(msg, "id", None),
        created_at=_iso_or_none(response_meta.get("created_at")),
    )


def memory_trace_view_from(trace: MemoryTrace, layer: str | None = None) -> MemoryTraceView:
    """MemoryTrace → MemoryTraceView；含 forgotten 与派生生命周期 status。"""
    metadata: dict = getattr(trace, "metadata", None) or {}
    raw_from = metadata.get("consolidated_from")
    from_count = len(raw_from) if isinstance(raw_from, (list, tuple, set)) else (1 if raw_from else 0)
    status = derive_memory_status(trace)
    return MemoryTraceView(
        id=trace.id,
        content=trace.content,
        type=trace.type.value if hasattr(trace.type, "value") else str(trace.type),
        strength=round(float(trace.strength), 4),
        decay_rate=round(float(trace.decay_rate), 4),
        access_count=int(trace.access_count),
        source=trace.source,
        created_at=_iso_or_none(trace.created_at),
        last_accessed=_iso_or_none(getattr(trace, "last_accessed", None)),
        forgotten=bool(metadata.get("forgotten", False)),
        layer=layer,
        status=status,
        consolidated=status == "consolidated",
        consolidated_from_count=from_count,
        importance=round(float(getattr(trace, "importance", 0.5) or 0.5), 4),
    )


class _RunEventLike(Protocol):
    event_id: str
    event_type: str
    payload: dict[str, Any]
    created_at: Any


def run_event_view_from(event: _RunEventLike) -> RunEventView:
    """RunEvent → RunEventView。"""
    return RunEventView(
        event_id=event.event_id,
        event_type=event.event_type,
        payload=dict(event.payload),
        created_at=_iso_or_none(event.created_at),
    )


def _extract_model_identifier(model_obj: Any) -> str | None:
    """从 BaseChatModel / FallbackChatModel / RunnableBinding 提取真实模型名。"""
    inner = model_obj
    for _ in range(8):
        if inner is None:
            return None
        if getattr(inner, "runnable", None) is not None:
            inner = inner.runnable
        elif getattr(inner, "bound", None) is not None:
            inner = inner.bound
        elif isinstance(getattr(inner, "models", None), (list, tuple)) and inner.models:
            active_idx = getattr(inner, "_active", 0)
            if not isinstance(active_idx, int) or not (0 <= active_idx < len(inner.models)):
                active_idx = 0
            inner = inner.models[active_idx]
        else:
            break
    candidate = getattr(inner, "model_name", None) or getattr(inner, "model", None)
    if isinstance(candidate, str):
        cleaned = candidate.strip()
        if cleaned and not cleaned.startswith("routed:"):
            return cleaned
    return None


def runtime_status_from_runtime(runtime: Any) -> RuntimeStatus:
    """AppRuntime → RuntimeStatus（防御式读取；能力未装配时给空态）。

    provider 在模型路由层解析，此处 best-effort（env ENGRAM_PROVIDER 或 None），
    /status 端点可在装配时补齐。
    """
    import os

    config = getattr(runtime, "config", None)
    runtime_cfg = getattr(config, "runtime", None) if config is not None else None

    mode: str | None = None
    if runtime_cfg is not None and hasattr(runtime_cfg, "expert_mode"):
        mode = "expert" if runtime_cfg.expert_mode else "lightweight"

    skills: list[dict[str, Any]] = []
    skill_manager = getattr(runtime, "skill_manager", None)
    if skill_manager is not None and hasattr(skill_manager, "list_skills"):
        try:
            skills = list(skill_manager.list_skills())
        except Exception:
            skills = []

    mcp: list[dict[str, Any]] = []
    mcp_manager = getattr(runtime, "mcp_manager", None)
    if mcp_manager is not None and hasattr(mcp_manager, "list_servers"):
        try:
            mcp = list(mcp_manager.list_servers())
        except Exception:
            mcp = []

    sandbox: dict[str, Any] = {}
    sandbox_cfg = getattr(config, "sandbox", None) if config is not None else None
    if sandbox_cfg is not None:
        use_val = getattr(sandbox_cfg, "use", None)
        reg_sb = getattr(runtime, "capability_registry", None)
        provider_obj = getattr(reg_sb, "sandbox_provider", None) if reg_sb is not None else None
        healthy = bool(use_val) and provider_obj is not None
        reason = ""
        if use_val and "DockerSandboxProvider" in str(use_val):
            import importlib.util
            import sys

            if "agent_sandbox" in sys.modules:
                has_sdk = sys.modules["agent_sandbox"] is not None
            else:
                try:
                    has_sdk = importlib.util.find_spec("agent_sandbox") is not None
                except ValueError:
                    has_sdk = False
            if not has_sdk:
                healthy = False
                reason = "agent-sandbox package missing"
            elif not getattr(sandbox_cfg, "sandbox_url", "") and shutil.which("docker") is None:
                healthy = False
                reason = "docker CLI not found"
        sandbox_timeout = getattr(sandbox_cfg, "idle_timeout", None)
        if sandbox_timeout is None:
            sandbox_timeout = getattr(sandbox_cfg, "timeout", None)
        sandbox = {
            "use": use_val,
            "timeout": sandbox_timeout,
            "enabled": bool(use_val),
            "healthy": healthy,
            "reason": reason,
            "local_profile": getattr(sandbox_cfg, "local_profile", "dev"),
            "workspace_mount": getattr(sandbox_cfg, "workspace_mount", ""),
            "workspace_mount_target": getattr(
                sandbox_cfg, "workspace_mount_target", "/mnt/engram/project"
            ),
            "sandbox_url": getattr(sandbox_cfg, "sandbox_url", ""),
        }

    from engram.backend.app.cli.probes import probe_deployment

    deployment_probe = probe_deployment()

    # web-config-surface：可用 provider 候选（含默认 model；绝不含密钥）
    models: list[dict[str, Any]] = []
    try:
        from engram.backend.agents.config.provider_config import (
            discover_available_providers,
        )

        for p in discover_available_providers():
            models.append({
                "provider": p.provider,
                "model": p.model,
                "is_default": bool(getattr(p, "default", False)),
            })
    except Exception:
        models = []

    context_window = 128000
    reg = getattr(runtime, "capability_registry", None)
    if reg is not None and hasattr(reg, "get_model"):
        try:
            from engram.backend.agents.context_engineering.utilities import resolve_window_size

            w = resolve_window_size(reg.get_model("researcher"))
            if isinstance(w, int) and w > 0:
                context_window = w
        except Exception as exc:
            logger.debug("resolve_window_size fallback to default: %s", type(exc).__name__)

    mcp_tool_count = 0
    try:
        from engram.backend.agents.agent_tools.mcp_metadata import count_mcp_tools

        mcp_tool_count = int(count_mcp_tools(runtime))
    except Exception as exc:
        logger.debug("count_mcp_tools fallback to 0: %s", type(exc).__name__)

    ma_cfg = getattr(runtime, "multiagent_config", None)
    ma_setup = getattr(runtime, "multiagent_setup", None)
    ma_registry = getattr(ma_setup, "specialist_registry", None) if ma_setup is not None else None
    ma_tools = getattr(ma_setup, "specialist_tools", ()) if ma_setup is not None else ()
    if ma_cfg is not None:
        ma_enabled = bool(getattr(ma_cfg, "enabled", False))
    else:
        ma_enabled = bool(ma_registry is not None or ma_tools)

    specialists: list[str] = []
    if ma_enabled:
        if ma_registry is not None and hasattr(ma_registry, "list_specialists"):
            try:
                specialists = [str(s) for s in ma_registry.list_specialists()]
            except Exception:
                specialists = (
                    [str(s) for s in (getattr(ma_cfg, "specialists_use", ()) or ())]
                    if ma_cfg is not None
                    else []
                )
        elif ma_cfg is not None:
            specialists = [str(s) for s in (getattr(ma_cfg, "specialists_use", ()) or ())]

    raw_max_concurrent = getattr(ma_cfg, "max_concurrent", 3) if ma_cfg is not None else 3
    max_concurrent = (
        int(raw_max_concurrent)
        if isinstance(raw_max_concurrent, int) and raw_max_concurrent > 0
        else 3
    )
    subagent_tool_groups = (
        [str(g) for g in (getattr(ma_cfg, "subagent_tool_groups", ()) or ())]
        if ma_cfg is not None
        else []
    )
    pi_status: dict[str, Any] = {
        "installed": False,
        "executable": None,
        "version": None,
        "npm_available": False,
        "credential_ok": False,
        "enabled": "pi" in specialists,
        "reason": "" if "pi" in specialists else "disabled",
    }
    if ma_enabled:
        try:
            from engram.backend.agents.multiagent.credentials.pi_credential import (
                PiCredentialProvider,
            )
            from engram.backend.agents.multiagent.installer.pi_installer import (
                PiInstaller,
            )

            cred_provider = (
                PiCredentialProvider(
                    config_provider=getattr(ma_cfg, "specialists_pi_provider", "") or None,
                    config_api_key=getattr(ma_cfg, "specialists_pi_api_key", "") or None,
                    config_base_url=getattr(ma_cfg, "specialists_pi_base_url", "") or None,
                    config_model=getattr(ma_cfg, "specialists_pi_model", "") or None,
                )
                if ma_cfg is not None
                else PiCredentialProvider()
            )
            diag = PiInstaller(
                auto_install=bool(getattr(ma_cfg, "specialists_pi_auto_install", False))
            ).get_diagnostics(cred_provider=cred_provider)
            pi_status.update(diag)
            pi_status["enabled"] = "pi" in specialists
            if "pi" in specialists:
                pi_status["reason"] = ""
        except Exception as exc:
            logger.debug("pi_status diagnostics fallback: %s", type(exc).__name__)

    multiagent: dict[str, Any] = {
        "enabled": ma_enabled,
        "specialists": specialists,
        "max_concurrent": max_concurrent,
        "subagent_tool_groups": subagent_tool_groups,
        "expert_only": False,
        "pi_status": pi_status,
    }

    tools: list[dict[str, Any]] = []
    try:
        from engram.backend.agents.agent_tools.available import get_available_tools
        from engram.backend.agents.agent_tools.mcp_metadata import is_mcp_tool

        seen_tools: set[str] = set()
        raw_tools: list[Any] = []
        reg_tools = getattr(reg, "tools", None) if reg is not None else None
        if isinstance(reg_tools, dict) and reg_tools:
            for tkey, tool in reg_tools.items():
                if tkey == "web_search_mcp":
                    continue
                raw_tools.append(tool)
        else:
            leader_tools = getattr(getattr(runtime, "leader_agent", None), "tools", None)
            if isinstance(leader_tools, (list, tuple)):
                raw_tools.extend(leader_tools)
            else:
                raw_tools.extend(get_available_tools(include_mcp=True))

        if mcp_manager is not None and hasattr(mcp_manager, "get_tools"):
            try:
                mcp_extra = mcp_manager.get_tools(["core", "deferred"])
                if isinstance(mcp_extra, (list, tuple, set)):
                    raw_tools.extend(mcp_extra)
            except Exception as exc:
                logger.debug("mcp_manager.get_tools fallback: %s", type(exc).__name__)

        if ma_enabled and isinstance(ma_tools, (list, tuple, set)):
            raw_tools.extend(ma_tools)

        for tool in raw_tools:
            name = str(getattr(tool, "name", None) or tool)
            if name in seen_tools:
                continue
            seen_tools.add(name)
            tools.append({
                "name": name,
                "source": "mcp" if (hasattr(tool, "metadata") and is_mcp_tool(tool)) else "builtin",
            })
    except Exception as exc:
        logger.debug("get_available_tools fallback to empty: %s", type(exc).__name__)

    from engram.backend.agents.mcp.guards.credential_sanitizer import CredentialSanitizer

    sanitizer = CredentialSanitizer()
    startup_warnings = [
        sanitizer.sanitize_text(str(w))
        for w in (getattr(runtime, "startup_warnings", ()) or ())
        if str(w).strip()
    ]
    raw_steps = getattr(runtime_cfg, "max_loop_steps", None) if runtime_cfg is not None else None
    default_max_loop_steps = int(raw_steps) if isinstance(raw_steps, int) and raw_steps > 0 else 20

    reasoning_effort_supported: bool | None = None
    if reg is not None and hasattr(reg, "get_model"):
        try:
            from engram.backend.agents.config.reasoning_effort import (
                effort_kwargs,
                provider_kind_for_model,
            )

            kind = provider_kind_for_model(reg.get_model("researcher"))
            reasoning_effort_supported = bool(effort_kwargs(kind, "low"))
        except Exception as exc:
            logger.debug("reasoning_effort_supported probe skipped: %s", type(exc).__name__)

    raw_model = getattr(runtime, "researcher_model_name", None)
    provider: str | None = (os.environ.get("ENGRAM_PROVIDER") or "").strip() or None
    if isinstance(raw_model, str) and raw_model.startswith("routed:"):
        chain_first = raw_model.removeprefix("routed:").split(",")[0].strip()
        if provider is None and chain_first:
            provider = chain_first

    researcher_model: Any = None
    extracted_model: str | None = None
    if reg is not None and hasattr(reg, "get_model"):
        try:
            researcher_model = reg.get_model("researcher")
            extracted_model = _extract_model_identifier(researcher_model)
        except Exception as exc:
            logger.debug("extract_model_identifier skipped: %s", type(exc).__name__)

    matched_entry: dict[str, Any] | None = None
    if provider is not None:
        for entry in models:
            if entry.get("provider") == provider:
                matched_entry = entry
                break
    if provider is None and models:
        for entry in models:
            if entry.get("is_default"):
                matched_entry = entry
                provider = entry.get("provider") or None
                break
        if matched_entry is None and len(models) == 1:
            matched_entry = models[0]
            provider = models[0].get("provider") or None

    if extracted_model:
        resolved_model: str | None = extracted_model
    elif (
        isinstance(raw_model, str)
        and raw_model.strip()
        and not raw_model.startswith("routed:")
        and raw_model != provider
    ):
        resolved_model = raw_model
    elif matched_entry is not None and (raw_model is not None or reg is not None):
        resolved_model = matched_entry.get("model") or raw_model
    else:
        resolved_model = raw_model

    return RuntimeStatus(
        model=resolved_model,
        provider=provider,
        mode=mode,
        deployment="docker" if deployment_probe.available else "venv",
        skills=skills,
        mcp=mcp,
        sandbox=sandbox,
        models=models,
        context_window=context_window,
        mcp_tool_count=mcp_tool_count,
        tools=tools,
        startup_warnings=startup_warnings,
        default_max_loop_steps=default_max_loop_steps,
        reasoning_effort_supported=reasoning_effort_supported,
        multiagent=multiagent,
    )
