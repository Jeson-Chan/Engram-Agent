from __future__ import annotations

import logging
import random
import string
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

from langchain_core.language_models import BaseChatModel
from pydantic import SecretStr

from engram.backend.agents.artifacts.local_store import LocalArtifactStore
from engram.backend.agents.capabilities.registry import CapabilityRegistry
from engram.backend.agents.config.loader import load_config
from engram.backend.agents.memory.bootstrap import (
    get_memory_worker,
    shutdown_memory_worker,
    start_memory_worker,
)
from engram.backend.agents.memory.config import set_memory_config
from engram.backend.agents.config.provider_config import ProviderConfig
from engram.backend.agents.config.schema import AppConfig
from engram.backend.agents.journal.run_journal import RunJournal
from engram.backend.agents.leader.agent import AgentRunResult, LeaderAgent
from engram.backend.agents.leader.factory import make_lead_agent
from engram.backend.agents.reporting.markdown_reporter import MarkdownReporter
from engram.backend.agents.runtime.run_manager import RunManager
from engram.backend.agents.agent_tools.available import get_available_tools, select_search_tool
from engram.backend.agents.multiagent.bootstrap import MultiAgentSetup, setup_multiagent
from engram.backend.agents.multiagent.config import load_multiagent_config

_PROJECT_ROOT = Path(__file__).parents[3]
_CST = timezone(timedelta(hours=8))
logger = logging.getLogger(__name__)


def _resolve_relative_paths(config: AppConfig) -> AppConfig:
    """把 config 里相对路径锚到 _PROJECT_ROOT——与 logs_root 同款处理。

    目前覆盖 ``context_governance.params.externalize_dir``（默认 ``.engram/externalized``）。
    之前没锚定，ExternalizerExecutor 直接 ``os.makedirs(self._dir)`` 按进程 CWD 解析——
    用户从 PowerShell 启动 ``engram``（默认 CWD=用户家目录）时，外化文件全部写到了
    ``C:\\Users\\<user>\\.engram\\externalized\\``，与项目目录下的 ``.engram/externalized``
    分家，用户在项目目录看不到任何外化记录（D12 现场定位）。
    """
    params = dict(config.context_governance.params)
    ext_dir = params.get("externalize_dir", ".engram/externalized")
    p = Path(ext_dir)
    if not p.is_absolute():
        p = (_PROJECT_ROOT / p).resolve()
    params["externalize_dir"] = str(p)
    # L4 memory.storage_path 锚定 _PROJECT_ROOT（01 D12，与 externalize_dir 同款）
    memory_path = Path(config.memory.storage_path)
    if not memory_path.is_absolute():
        memory_path = (_PROJECT_ROOT / memory_path).resolve()
    config = replace(config, memory=replace(config.memory, storage_path=str(memory_path)))
    return replace(
        config,
        context_governance=replace(config.context_governance, params=params),
    )


def _make_thread_id() -> str:
    ts = datetime.now(_CST).strftime("%Y%m%dT%H%M%S")
    suffix = "".join(random.choices(string.ascii_lowercase + string.digits, k=4))
    return f"thread-{ts}-{suffix}"


def _run_async_blocking(coro: Any) -> Any:
    """在同步上下文安全执行协程（兼容当前线程已有运行中事件循环的场景）。"""
    import asyncio

    try:
        asyncio.get_running_loop()
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, coro).result()
    except RuntimeError:
        return asyncio.run(coro)


def _build_chat_model(config: ProviderConfig) -> BaseChatModel:
    config.require_api_key()
    if config.provider == "deepseek":
        from langchain_deepseek import ChatDeepSeek
        return ChatDeepSeek(model=config.model, api_key=SecretStr(config.api_key))
    if config.provider in ("openai", "qwen"):
        from langchain_openai import ChatOpenAI
        kwargs: dict[str, Any] = {"model": config.model, "api_key": config.api_key}
        if config.base_url:
            kwargs["base_url"] = config.base_url
        return ChatOpenAI(**kwargs)
    raise ValueError(f"unsupported provider: {config.provider}")


@dataclass
class AppRuntime:
    config: AppConfig
    capability_registry: CapabilityRegistry
    run_manager: RunManager
    researcher_model_name: str
    thread_id: str
    thread_dir: Path
    thread_journal: RunJournal
    leader_agent: LeaderAgent
    mcp_manager: Any = None
    artifact_server: Any = None
    skill_manager: Any = None
    multiagent_setup: MultiAgentSetup | None = None
    multiagent_config: Any | None = None
    memory_worker: Any = None
    startup_warnings: list[str] = field(default_factory=list)
    _runtime_holder: list[Any] | None = field(default=None, repr=False)

    def run_question(
        self,
        question: str,
        thread_id: str | None = None,
        user_id: str | None = "default-user",
        run_id: str | None = None,
    ) -> AgentRunResult:
        effective_thread_id = thread_id or self.thread_id
        context = self.run_manager.create_run(
            thread_id=effective_thread_id,
            user_id=user_id,
            run_id=run_id,
            model_name=self.researcher_model_name,
            thread_dir=self.thread_dir,
        )
        self.run_manager.mark_running(context.run_id)
        try:
            result = self.leader_agent.run(question, context)
            self.run_manager.mark_success(context.run_id)
            return result
        except Exception as exc:
            self.run_manager.mark_failed(context.run_id, str(exc))
            raise
        finally:
            if self.skill_manager is not None and hasattr(self.skill_manager, "get_post_run_worker"):
                worker = self.skill_manager.get_post_run_worker()
                if worker is not None:
                    try:
                        worker.flush(timeout=5.0)
                    except Exception:
                        pass

    def switch_expert_mode(self, expert_mode: bool) -> AppRuntime:
        """切换 expert 模式，精准重建受影响部分，保留 thread 连续性。

        重建：config + run_manager + leader_agent（依赖 expert_mode 编译参数）。
        保留：thread_id / thread_dir / thread_journal / capability_registry /
        researcher_model_name（checkpointer state 跨模式连续，MCP/models 不重载）。

        返回新 AppRuntime 实例（不可变语义），CLI 用 runtime = runtime.switch_expert_mode(...)。
        """
        new_config = load_config(expert_mode=expert_mode)
        logs_root = Path(new_config.runtime.logs_root)
        if not logs_root.is_absolute():
            logs_root = _PROJECT_ROOT / logs_root
        new_config = replace(
            new_config,
            runtime=replace(new_config.runtime, logs_root=str(logs_root)),
        )
        # 锚定 externalize_dir 等治理层相对路径到项目根（同 logs_root 处理）
        new_config = _resolve_relative_paths(new_config)
        # 必须传 context_governance——否则 _build_middlewares 看到 None 会跳过整个
        # 治理层（StrategyMiddleware 不挂），切换 expert 后 budget/fraction/压缩全部失效，
        # 与 D12 "minimal 未注册" 故障现象相同。
        new_leader = make_lead_agent(
            expert_mode=expert_mode,
            capability_registry=self.capability_registry,
            context_governance=new_config.context_governance,
            sandbox_provider=getattr(self.capability_registry, "sandbox_provider", None),
            artifact_server=self.artifact_server,
            mcp_audit_middleware=self.mcp_manager.get_audit_middleware() if self.mcp_manager else None,
            skill_injection_middleware=self.skill_manager.get_injection_middleware() if self.skill_manager else None,
            skill_metrics_middleware=self.skill_manager.get_metrics_middleware() if self.skill_manager else None,
            specialist_tools=list(self.multiagent_setup.specialist_tools) if self.multiagent_setup else None,
            orchestration_middleware=self.multiagent_setup.orchestration_middleware if self.multiagent_setup else None,
            memory_provider=getattr(self.capability_registry, "memory_provider", None),
            memory_config=self.config.memory,
            memory_worker=get_memory_worker(),
        )
        self.thread_journal.append("mode.switched", {
            "expert_mode": expert_mode,
            "thread_id": self.thread_id,
        })
        new_runtime = AppRuntime(
            config=new_config,
            capability_registry=self.capability_registry,
            run_manager=RunManager(
                new_config,
                run_store=getattr(self.run_manager, "run_store", None),
            ),
            researcher_model_name=self.researcher_model_name,
            thread_id=self.thread_id,
            thread_dir=self.thread_dir,
            thread_journal=self.thread_journal,
            leader_agent=new_leader,
            mcp_manager=self.mcp_manager,
            artifact_server=self.artifact_server,
            skill_manager=self.skill_manager,
            multiagent_setup=self.multiagent_setup,
            multiagent_config=self.multiagent_config,
            memory_worker=self.memory_worker or get_memory_worker(),
            startup_warnings=list(self.startup_warnings),
            _runtime_holder=self._runtime_holder,
        )
        if self._runtime_holder is not None:
            self._runtime_holder[0] = new_runtime
        return new_runtime

    def reload_mcp_tools(self, *, refresh: bool = True) -> AppRuntime:
        """MCP 工具变更后刷新连接、同步能力注册表与治理元数据并重建 LeaderAgent graph。

        复用 switch_expert_mode 模式：重建 leader_agent（新工具注入），保留 thread_id /
        thread_dir / thread_journal / capability_registry，checkpointer state 跨重建连续。
        """
        new_config = self.config
        if self.mcp_manager is not None:
            if refresh and hasattr(self.mcp_manager, "refresh"):
                _run_async_blocking(self.mcp_manager.refresh())

            from engram.backend.agents.agent_tools.available import SANDBOX_TOOL_NAMES
            from engram.backend.agents.agent_tools.mcp_metadata import is_mcp_tool

            existing_tools = (
                dict(self.capability_registry.tools)
                if isinstance(getattr(self.capability_registry, "tools", None), dict)
                else {}
            )
            preserved_non_mcp = {
                name: tool
                for name, tool in existing_tools.items()
                if name != "web_search_mcp" and not is_mcp_tool(tool)
            }
            if hasattr(self.mcp_manager, "register_external_tools"):
                sandbox_list = [
                    t for name, t in preserved_non_mcp.items() if name in SANDBOX_TOOL_NAMES
                ]
                self.mcp_manager.register_external_tools(
                    builtin_tools=get_available_tools(),
                    sandbox_tools=sandbox_list,
                )

            mcp_tools = self.mcp_manager.get_tools(["core", "deferred"])
            new_tools = dict(preserved_non_mcp)
            for tool in mcp_tools:
                new_tools[tool.name] = tool
            search_tool = select_search_tool(mcp_tools)
            if search_tool is not None:
                new_tools["web_search_mcp"] = search_tool

            if isinstance(getattr(self.capability_registry, "tools", None), dict):
                self.capability_registry.tools.clear()
                self.capability_registry.tools.update(new_tools)

            if hasattr(self.mcp_manager, "registry") and hasattr(
                self.mcp_manager.registry, "get_all_metadata"
            ):
                tool_metadata = self.mcp_manager.registry.get_all_metadata()
                if hasattr(new_config, "context_governance") and hasattr(
                    new_config.context_governance, "params"
                ):
                    cg_params = dict(new_config.context_governance.params)
                    cg_params["tool_metadata"] = tool_metadata
                    new_config = replace(
                        new_config,
                        context_governance=replace(
                            new_config.context_governance, params=cg_params
                        ),
                    )

        expert_mode = (
            new_config.runtime.expert_mode
            if hasattr(new_config.runtime, "expert_mode")
            else False
        )
        new_leader = make_lead_agent(
            expert_mode=expert_mode,
            capability_registry=self.capability_registry,
            context_governance=new_config.context_governance,
            sandbox_provider=getattr(self.capability_registry, "sandbox_provider", None),
            artifact_server=self.artifact_server,
            mcp_audit_middleware=self.mcp_manager.get_audit_middleware() if self.mcp_manager else None,
            skill_injection_middleware=self.skill_manager.get_injection_middleware() if self.skill_manager else None,
            skill_metrics_middleware=self.skill_manager.get_metrics_middleware() if self.skill_manager else None,
            specialist_tools=list(self.multiagent_setup.specialist_tools) if self.multiagent_setup else None,
            orchestration_middleware=self.multiagent_setup.orchestration_middleware if self.multiagent_setup else None,
            memory_provider=getattr(self.capability_registry, "memory_provider", None),
            memory_config=new_config.memory,
            memory_worker=get_memory_worker(),
        )
        self.thread_journal.append("mcp.tools_reloaded", {"thread_id": self.thread_id})
        new_runtime = AppRuntime(
            config=new_config,
            capability_registry=self.capability_registry,
            run_manager=self.run_manager,
            researcher_model_name=self.researcher_model_name,
            thread_id=self.thread_id,
            thread_dir=self.thread_dir,
            thread_journal=self.thread_journal,
            leader_agent=new_leader,
            mcp_manager=self.mcp_manager,
            artifact_server=self.artifact_server,
            skill_manager=self.skill_manager,
            multiagent_setup=self.multiagent_setup,
            multiagent_config=self.multiagent_config,
            memory_worker=self.memory_worker or get_memory_worker(),
            startup_warnings=list(self.startup_warnings),
            _runtime_holder=self._runtime_holder,
        )
        if self._runtime_holder is not None:
            self._runtime_holder[0] = new_runtime
        return new_runtime

    def switch_model(self, provider: str, model: str | None = None) -> AppRuntime:
        """热切换 LLM provider/model。重建 researcher+reporter model + capability_registry
        + leader_agent，保留 thread_id / thread_dir / thread_journal / mcp_manager /
        artifact_server / skill_manager / sandbox_provider（checkpointer state 跨切换连续）。

        等价于 CLI ``--provider X --model Y`` 重启，但不丢 thread。同 ``switch_expert_mode``
        不可变语义——返回新 AppRuntime，CLI 用 runtime = runtime.switch_model(...)。

        provider 必须是 MODEL_PROVIDERS 里 enabled 的项；model=None 用 provider 默认 model。
        单 provider 模式（不走 FallbackChatModel 路由链），reporter = researcher。
        """
        from engram.backend.agents.config.model_router import ModelRouter

        router = ModelRouter()
        new_model = router.build_single(provider, model)  # 校验 provider + api_key，失败抛 ProviderConfigError
        new_reporter = new_model
        new_registry = CapabilityRegistry(
            models={"researcher": new_model, "reporter": new_reporter},
            tools=self.capability_registry.tools,
            reporter=self.capability_registry.reporter,
            artifact_store=self.capability_registry.artifact_store,
            sandbox_provider=self.capability_registry.sandbox_provider,
            skill_store=self.capability_registry.skill_store,
            specialist_registry=self.capability_registry.specialist_registry,
            subagent_provider=self.capability_registry.subagent_provider,
            memory_provider=self.capability_registry.memory_provider,
        )
        expert_mode = self.config.runtime.expert_mode
        new_leader = make_lead_agent(
            expert_mode=expert_mode,
            capability_registry=new_registry,
            context_governance=self.config.context_governance,
            sandbox_provider=getattr(new_registry, "sandbox_provider", None),
            artifact_server=self.artifact_server,
            mcp_audit_middleware=self.mcp_manager.get_audit_middleware() if self.mcp_manager else None,
            skill_injection_middleware=self.skill_manager.get_injection_middleware() if self.skill_manager else None,
            skill_metrics_middleware=self.skill_manager.get_metrics_middleware() if self.skill_manager else None,
            specialist_tools=list(self.multiagent_setup.specialist_tools) if self.multiagent_setup else None,
            orchestration_middleware=self.multiagent_setup.orchestration_middleware if self.multiagent_setup else None,
            memory_provider=getattr(self.capability_registry, "memory_provider", None),
            memory_config=self.config.memory,
            memory_worker=get_memory_worker(),
        )
        self.thread_journal.append("model.switched", {
            "provider": provider,
            "model": model or "default",
            "thread_id": self.thread_id,
        })
        new_runtime = AppRuntime(
            config=self.config,
            capability_registry=new_registry,
            run_manager=self.run_manager,
            researcher_model_name=model or provider,
            thread_id=self.thread_id,
            thread_dir=self.thread_dir,
            thread_journal=self.thread_journal,
            leader_agent=new_leader,
            mcp_manager=self.mcp_manager,
            artifact_server=self.artifact_server,
            skill_manager=self.skill_manager,
            multiagent_setup=self.multiagent_setup,
            multiagent_config=self.multiagent_config,
            memory_worker=self.memory_worker or get_memory_worker(),
            startup_warnings=list(self.startup_warnings),
            _runtime_holder=self._runtime_holder,
        )
        if self._runtime_holder is not None:
            self._runtime_holder[0] = new_runtime
        return new_runtime


def _load_sandbox_provider(config: AppConfig) -> Any:
    """反射加载 sandbox provider。config.sandbox.use 为空则返 None（Grill #9）。"""
    sandbox_config = config.sandbox
    if not sandbox_config.use:
        return None
    import importlib

    module_path, _, class_name = sandbox_config.use.partition(":")
    module = importlib.import_module(module_path)
    provider_cls = getattr(module, class_name)
    path_mappings = _build_path_mappings(sandbox_config)
    return provider_cls(path_mappings=path_mappings, sandbox_config=sandbox_config)


def _load_memory_provider(config: AppConfig) -> Any:
    """反射加载 memory provider。config.memory.use 为空则返 None。

    照抄 _load_sandbox_provider 反射模式（01 介入点 11.1）。
    config.memory.use="default" 时调 get_memory_provider()（内部 build_default_provider）。
    """
    memory_config = config.memory
    if not memory_config.use:
        return None
    from engram.backend.agents.memory.bootstrap import get_memory_provider

    return get_memory_provider()


def _build_path_mappings(sandbox_config: Any) -> list:
    """从 config 构造 PathMapping 列表。路径锚定 .engram/sandbox/local/（类型分层）。"""
    from engram.backend.agents.sandbox.types import PathMapping

    sandbox_root = _PROJECT_ROOT / ".engram" / "sandbox" / "local"
    mappings = [
        PathMapping("/mnt/engram/user-data/workspace", str(sandbox_root / "workspace")),
        PathMapping("/mnt/engram/user-data/uploads", str(sandbox_root / "uploads")),
        PathMapping("/mnt/engram/user-data/outputs", str(sandbox_root / "outputs")),
    ]
    for mount in sandbox_config.mounts:
        mappings.append(PathMapping(mount.container_path, mount.host_path, mount.read_only))
    return mappings


def _build_evolution_manager(skill_manager: Any, llm: Any, journal: Any) -> Any:
    """建 EvolutionManager（Layer 2a）注入 SkillManager。

    委托 SkillManager.build_evolution_manager，与手动 /skill evolve 懒装配复用同一实现。
    """
    return skill_manager.build_evolution_manager(llm=llm, journal=journal, project_root=_PROJECT_ROOT)


def _build_eval_layer(skill_manager: Any, llm: Any) -> Any:
    """建 L3 EvalLayer 注入 SkillManager。

    lazy import eval 模块（避免循环依赖）。
    若 EvolutionManager 已装配，替换其 eval_bridge 为 RegistryEvalBridge。
    """
    from engram.backend.agents.skill.eval import EvalLayer
    from engram.backend.agents.skill.eval.analyzers.contract_compiler import ContractCompiler
    from engram.backend.agents.skill.eval.analyzers.response_contract_checker import (
        ResponseContractChecker,
    )
    from engram.backend.agents.skill.eval.analyzers.skill_judgment_analyzer import (
        SkillJudgmentAnalyzer,
    )
    from engram.backend.agents.skill.eval.analyzers.task_quality_judge import (
        TaskQualityJudge,
    )
    from engram.backend.agents.skill.eval.registry import EvalRegistry, RegistryEvalBridge
    from engram.backend.agents.skill.eval.runtime_tracker import RuntimeTracker

    cfg = skill_manager.config.eval_config
    store = skill_manager.store

    checker = ResponseContractChecker(ContractCompiler())
    registry = EvalRegistry(checker)
    bridge = RegistryEvalBridge(registry)

    judgment_analyzer = SkillJudgmentAnalyzer(llm, store) if cfg.judgment_enabled else None
    task_judge = TaskQualityJudge(llm, store) if cfg.task_judge_enabled else None
    runtime_tracker = RuntimeTracker(store, cfg.degradation_delta)

    # 替换 EvolutionManager 的 eval_bridge 并注入 runtime_tracker 到 GitRatchet（若已装配）
    evo = skill_manager.get_evolution_manager()
    if evo is not None:
        evo._eval_bridge = bridge
        if getattr(evo, "_ratchet", None) is not None:
            evo._ratchet._runtime_tracker = runtime_tracker

    return EvalLayer(
        bridge=bridge,
        judgment_analyzer=judgment_analyzer,
        task_judge=task_judge,
        runtime_tracker=runtime_tracker,
    )


_SUBAGENT_BLOCKED_TOOLS = frozenset({"save_memory", "present_files"})


def _is_mcp_registry_tool(name: str, tool: Any) -> bool:
    from langchain_core.tools import BaseTool
    from engram.backend.agents.agent_tools.mcp_metadata import (
        MCP_TOOL_METADATA_KEY,
        is_mcp_tool,
    )

    if name == "web_search_mcp":
        return True
    if isinstance(tool, BaseTool):
        return is_mcp_tool(tool)
    meta = getattr(tool, "metadata", None)
    return isinstance(meta, dict) and bool(meta.get(MCP_TOOL_METADATA_KEY))


def _filter_registry_for_subagent(
    reg: CapabilityRegistry,
    tool_groups: tuple[str, ...],
) -> CapabilityRegistry:
    """Filter CapabilityRegistry for leaf subagent per ENGRAM_MULTIAGENT_SUBAGENT_TOOL_GROUPS.

    Always strips ``delegate_to_*``, ``save_memory``, and ``present_files``, and clears
    ``specialist_registry``, ``subagent_provider``, and ``memory_provider`` so leaf
    subagents remain isolated and cannot recursively spawn.
    """
    groups = {g.strip().lower() for g in tool_groups if g and g.strip()}
    allow_all = "all" in groups
    allow_core = allow_all or ("core" in groups)
    allow_mcp = allow_all or ("mcp" in groups)

    filtered_tools: dict[str, Any] = {}
    for name, tool in (reg.tools or {}).items():
        if name.startswith("delegate_to_") or name in _SUBAGENT_BLOCKED_TOOLS:
            continue
        if allow_all:
            filtered_tools[name] = tool
            continue
        is_mcp = _is_mcp_registry_tool(name, tool)
        if is_mcp and allow_mcp:
            filtered_tools[name] = tool
        elif not is_mcp and allow_core:
            filtered_tools[name] = tool

    return replace(
        reg,
        tools=filtered_tools,
        specialist_registry=None,
        subagent_provider=None,
        memory_provider=None,
    )


def bootstrap_runtime(
    expert_mode: bool = False,
    provider: str | None = None,
    model: str | None = None,
    cli_overrides: dict[str, Any] | None = None,
) -> AppRuntime:
    config = load_config(expert_mode=expert_mode, cli_overrides=cli_overrides)
    logs_root = Path(config.runtime.logs_root)
    if not logs_root.is_absolute():
        logs_root = _PROJECT_ROOT / logs_root
    config = replace(
        config,
        runtime=replace(config.runtime, logs_root=str(logs_root)),
    )
    # 锚定 externalize_dir 等治理层相对路径到项目根（同 logs_root 处理）
    config = _resolve_relative_paths(config)

    # Thread-level setup — journal created BEFORE MCP/LLM loading.
    thread_id = _make_thread_id()
    threads_root = logs_root / "threads"
    thread_dir = threads_root / thread_id
    thread_dir.mkdir(parents=True, exist_ok=True)
    thread_journal = RunJournal(
        run_id=thread_id,
        events_path=thread_dir / "thread-events.jsonl",
    )
    thread_journal.append("thread.started", {
        "expert_mode": expert_mode,
        "provider": provider or "default",
    })

    # LLM construction — 角色化智能路由（deepseek 兜底），或 CLI --provider 强制单 provider。
    from engram.backend.agents.config.model_router import ModelRouter

    router = ModelRouter()
    if provider:
        researcher_model = router.build_single(provider, model)
        reporter_model = researcher_model
        thread_journal.append("llm.constructed", {
            "mode": "single",
            "provider": provider,
            "model": model or "default",
        })
        researcher_model_name = model or provider
    else:
        researcher_model = router.build_model("researcher")
        reporter_model = router.build_model("reporter")
        thread_journal.append("llm.constructed", {
            "mode": "routed",
            "researcher_chain": router.chain_names("researcher"),
            "reporter_chain": router.chain_names("reporter"),
        })
        researcher_model_name = "routed:" + ",".join(router.chain_names("researcher"))

    # MCP tool loading — 通过 McpManager 门面加载，配置化 + 熔断器 + fallback。
    tools: dict[str, Any] = {}

    # builtin 工具（ddg_search / read_snapshot）——始终注册，MCP 未启用时的唯一搜索来源。
    # 之前遗漏此调用导致 MCP 关闭时 agent 无任何搜索工具可用。
    builtin_tools = get_available_tools(groups=["core"])
    for t in builtin_tools:
        tools[t.name] = t
    thread_journal.append("builtin.tools_loaded", {"tools": list(tools.keys())})

    mcp_manager = None
    mcp_audit_middleware = None
    try:
        from engram.backend.agents.mcp import build_mcp_manager

        mcp_manager = build_mcp_manager()
        if mcp_manager is not None:
            import atexit

            _run_async_blocking(mcp_manager.load_startup())

            def _shutdown_mcp(mgr: Any = mcp_manager) -> None:
                try:
                    _run_async_blocking(mgr.shutdown())
                except Exception as exc:
                    logger.debug("MCP shutdown failed on exit: %s", exc)

            atexit.register(_shutdown_mcp)

            mcp_tools = mcp_manager.get_tools(["core", "deferred"])
            for tool in mcp_tools:
                tools[tool.name] = tool
            search_tool = select_search_tool(mcp_tools)
            if search_tool:
                tools["web_search_mcp"] = search_tool
            mcp_audit_middleware = mcp_manager.get_audit_middleware()
            # 注入 tool_metadata 到 context_governance.params，供外化层按工具调阈值
            tool_metadata = mcp_manager.registry.get_all_metadata()
            if tool_metadata:
                cg_params = dict(config.context_governance.params)
                cg_params["tool_metadata"] = tool_metadata
                config = replace(
                    config,
                    context_governance=replace(config.context_governance, params=cg_params),
                )
            thread_journal.append("mcp.loaded", {
                "tools": list(tools.keys()),
                "count": len(tools),
            })
        else:
            thread_journal.append("mcp.skipped", {"reason": "disabled"})
    except Exception as exc:
        thread_journal.append("mcp.load_failed", {"error": str(exc)})

    # Registry + LeaderAgent — built ONCE per thread, reused across runs.
    # Sandbox 装配（Grill #9：config 配了 provider 就加载，不论模式）
    sandbox_provider = _load_sandbox_provider(config)
    sandbox_tools = []
    artifact_server = None
    if sandbox_provider is not None:
        from engram.backend.agents.artifacts.server import ArtifactServer
        from engram.backend.agents.sandbox.integration.tools import make_sandbox_tools
        from engram.backend.agents.sandbox.integration.bootstrap_sandbox import (
            register_sandbox_shutdown,
        )

        sandbox_tools = make_sandbox_tools(
            sandbox_provider,
            allow_host_bash=getattr(config.sandbox, "allow_host_bash", True),
        )
        register_sandbox_shutdown(sandbox_provider)
        artifact_server = ArtifactServer()
        artifact_server.start()

    # Skill 模块加载 — build_skill_manager 读 .env，enabled=false 或无目录返 None。
    skill_manager = None
    skill_injection_middleware = None
    skill_metrics_middleware = None
    try:
        from engram.backend.agents.skill import build_skill_manager

        skill_manager = build_skill_manager()
        if skill_manager is not None:
            skill_manager.load_startup(llm=researcher_model)
            skill_injection_middleware = skill_manager.get_injection_middleware()
            skill_metrics_middleware = skill_manager.get_metrics_middleware()
            thread_journal.append("skill.loaded", {
                "skills": [s["name"] for s in skill_manager.list_skills()],
            })
            # 自进化装配（Layer 2a）：evolve_enabled=true 时建 EvolutionManager 注入
            if skill_manager.config.evolve_enabled:
                try:
                    skill_manager.set_evolution_manager(
                        _build_evolution_manager(skill_manager, researcher_model, thread_journal)
                    )
                    thread_journal.append("skill.evolve_loaded", {})
                except Exception as exc:
                    thread_journal.append("skill.evolve_load_failed", {"error": str(exc)})
            # L3 eval 装配：eval_config.enabled=true 时建 EvalLayer 注入（可独立于 evolve 开启）
            if skill_manager.config.eval_config.enabled:
                try:
                    skill_manager.set_eval_layer(
                        _build_eval_layer(skill_manager, researcher_model)
                    )
                    thread_journal.append("skill.eval_loaded", {})
                except Exception as exc:
                    thread_journal.append("skill.eval_load_failed", {"error": str(exc)})
            # 生产回合末异步 worker 装配（Eval 或 Evolution 任一开启即启动）
            if skill_manager.get_evolution_manager() is not None or skill_manager.get_eval_layer() is not None:
                try:
                    import atexit
                    from engram.backend.agents.skill.worker import SkillPostRunWorker

                    post_run_worker = SkillPostRunWorker(skill_manager)
                    post_run_worker.start()
                    skill_manager.set_post_run_worker(post_run_worker)
                    atexit.register(post_run_worker.shutdown)
                    thread_journal.append("skill.post_run_worker_started", {})
                except Exception as exc:
                    thread_journal.append("skill.post_run_worker_failed", {"error": str(exc)})
        else:
            thread_journal.append("skill.skipped", {"reason": "disabled or no skills dir"})
    except Exception as exc:
        thread_journal.append("skill.load_failed", {"error": str(exc)})

    all_tools = {**tools, **{t.name: t for t in sandbox_tools}}
    if mcp_manager is not None:
        mcp_manager.register_external_tools(
            builtin_tools=get_available_tools(),
            sandbox_tools=sandbox_tools,
        )
        tool_metadata = mcp_manager.registry.get_all_metadata()
        if tool_metadata:
            cg_params = dict(config.context_governance.params)
            cg_params["tool_metadata"] = tool_metadata
            config = replace(
                config,
                context_governance=replace(config.context_governance, params=cg_params),
            )

    # Multi-Agent orchestration 装配 — enabled=false 时返空 setup（lead agent 行为不变）
    ma_config = load_multiagent_config()
    runtime_holder: list[Any] = [None]
    registry: CapabilityRegistry | None = None

    # Bug A 修复：注入 agent_factory 让 SubagentRuntime 可用（设计文档 46 §4.1）
    # _subagent_factory 构造 leaf-role lead agent（复用 lead agent 构造，但 leaf 不能再 delegate）。
    # 通过 runtime_holder[0] 读取最新 AppRuntime，确保 /model、/mcp reload 与请求级切换自动生效。
    def _subagent_factory() -> Any:
        """Leaf-role lead agent factory for self-copy subagent.

        复用 lead agent 构造逻辑，但 leaf role 限制：
        - specialist_tools=None（leaf 看不到 delegate_to_* tool，不能再 spawn）
        - orchestration_middleware=None（leaf 不挂 OrchestrationMiddleware）
        - _filter_registry_for_subagent 按 subagent_tool_groups 过滤并移除
          delegate_to_* / save_memory / present_files
        这些限制让子 agent 无法递归 spawn（INVARIANT：max_spawn_depth=1 leaf-only MVP）。

        事件循环 bug 修复：checkpointer=InMemorySaver()——子 agent graph 经
        LeaderAgent.invoke 的 asyncio.run() 在新循环上跑；全局 AsyncPostgresSaver
        单例（lifespan 在主循环上预装）的池/TTL Event 绑定主循环，跨循环 await
        崩溃（SpecialistCrashError "bound to a different event loop"）。
        子 agent isolated-context 跑完即弃，InMemorySaver 即可。
        每次调用独立实例：InMemorySaver 跨循环复用同样不安全，且子 agent
        状态本就无需跨次保留。
        """
        from langgraph.checkpoint.memory import InMemorySaver

        active_rt = runtime_holder[0]
        active_config = active_rt.config if active_rt is not None else config
        active_registry = (
            active_rt.capability_registry if active_rt is not None else registry
        )
        if active_registry is None:
            raise RuntimeError("capability_registry not initialized")
        active_ma_config = (
            getattr(active_rt, "multiagent_config", None)
            if active_rt is not None
            else None
        ) or ma_config
        active_expert = bool(
            getattr(getattr(active_config, "runtime", None), "expert_mode", expert_mode)
        )
        active_sandbox = getattr(active_registry, "sandbox_provider", sandbox_provider)
        active_artifact_server = (
            active_rt.artifact_server if active_rt is not None else artifact_server
        )
        active_mcp_mgr = (
            active_rt.mcp_manager if active_rt is not None else mcp_manager
        )
        active_skill_mgr = (
            active_rt.skill_manager if active_rt is not None else skill_manager
        )
        tool_groups = tuple(
            getattr(active_ma_config, "subagent_tool_groups", ("core",))
        )
        groups_set = {g.strip().lower() for g in tool_groups if g and g.strip()}
        active_mcp_audit = (
            (
                active_mcp_mgr.get_audit_middleware()
                if active_mcp_mgr is not None
                else mcp_audit_middleware
            )
            if ("all" in groups_set or "mcp" in groups_set)
            else None
        )
        active_skill_inj = (
            active_skill_mgr.get_injection_middleware()
            if active_skill_mgr is not None
            else skill_injection_middleware
        )
        active_skill_metrics = (
            active_skill_mgr.get_metrics_middleware()
            if active_skill_mgr is not None
            else skill_metrics_middleware
        )
        filtered_registry = _filter_registry_for_subagent(
            active_registry, tool_groups
        )

        return make_lead_agent(
            expert_mode=active_expert,
            capability_registry=filtered_registry,
            context_governance=active_config.context_governance,
            sandbox_provider=active_sandbox,
            artifact_server=active_artifact_server,
            mcp_audit_middleware=active_mcp_audit,
            skill_injection_middleware=active_skill_inj,
            skill_metrics_middleware=active_skill_metrics,
            specialist_tools=None,              # leaf 不能再 delegate
            orchestration_middleware=None,     # leaf 不挂 OrchestrationMiddleware
            memory_provider=None,              # leaf 隔离上下文，不挂载 save_memory
            memory_config=None,
            memory_worker=None,
            checkpointer=InMemorySaver(),       # 跨循环安全（见 docstring）
        )

    ma_setup = setup_multiagent(
        ma_config,
        agent_factory=_subagent_factory,
    )

    # 同步 AppConfig.memory → 全局单例（middleware/worker/manager 从 get_memory_config() 取）
    set_memory_config(config.memory)
    startup_warnings: list[str] = []
    try:
        memory_provider = _load_memory_provider(config)
    except Exception as exc:
        warn = (
            f"Memory backend initialization failed ({type(exc).__name__}: {exc}); "
            f"falling back to MarkdownFileStore ({config.memory.storage_path})"
        )
        logger.warning(warn)
        startup_warnings.append(warn)
        thread_journal.append("memory.degraded", {"warnings": [warn]})
        from engram.backend.agents.memory.bootstrap import set_memory_provider
        from engram.backend.agents.memory.strategies.default.store import MarkdownFileStore
        from engram.backend.agents.memory.strategies.default.strategy import (
            build_default_provider,
        )

        def _append_journal(ev: str, payload: dict[str, Any]) -> None:
            thread_journal.append(ev, payload)

        memory_provider = build_default_provider(
            store=MarkdownFileStore(config.memory.storage_path),
            journal=_append_journal,
        )
        set_memory_provider(memory_provider)
    else:
        provider_warnings = list(getattr(memory_provider, "degradation_warnings", ()) or ())
        if provider_warnings:
            startup_warnings.extend(provider_warnings)
            thread_journal.append("memory.degraded", {"warnings": provider_warnings})
    memory_worker = None
    if memory_provider is not None:
        from engram.backend.agents.agent_tools.builtin.save_memory import (
            make_save_memory_tool,
        )

        save_memory_tool = make_save_memory_tool(memory_provider)
        tools["save_memory"] = save_memory_tool
        all_tools["save_memory"] = save_memory_tool
        memory_worker = start_memory_worker(memory_provider.manager(), researcher_model)
        import atexit
        atexit.register(shutdown_memory_worker)
    registry = CapabilityRegistry(
        models={"researcher": researcher_model, "reporter": reporter_model},
        tools=all_tools,
        reporter=MarkdownReporter(),
        artifact_store=LocalArtifactStore(),
        sandbox_provider=sandbox_provider,
        skill_store=skill_manager.store if skill_manager else None,
        specialist_registry=ma_setup.specialist_registry,
        subagent_provider=ma_setup.subagent_provider,
        memory_provider=memory_provider,
    )
    leader_agent = make_lead_agent(
        expert_mode=expert_mode,
        capability_registry=registry,
        context_governance=config.context_governance,
        sandbox_provider=sandbox_provider,
        artifact_server=artifact_server,
        mcp_audit_middleware=mcp_audit_middleware,
        skill_injection_middleware=skill_injection_middleware,
        skill_metrics_middleware=skill_metrics_middleware,
        specialist_tools=list(ma_setup.specialist_tools) if ma_setup.specialist_tools else None,
        orchestration_middleware=ma_setup.orchestration_middleware,
        memory_provider=memory_provider,
        memory_config=config.memory,
        memory_worker=memory_worker,
    )
    thread_journal.append("agent.constructed", {
        "expert_mode": expert_mode,
        "middleware_count": 6,
        "tools_count": len(tools),
    })

    runtime = AppRuntime(
        config=config,
        capability_registry=registry,
        run_manager=RunManager(config),
        researcher_model_name=researcher_model_name,
        thread_id=thread_id,
        thread_dir=thread_dir,
        thread_journal=thread_journal,
        leader_agent=leader_agent,
        mcp_manager=mcp_manager,
        artifact_server=artifact_server,
        skill_manager=skill_manager,
        multiagent_setup=ma_setup,
        multiagent_config=ma_config,
        memory_worker=memory_worker,
        startup_warnings=startup_warnings,
        _runtime_holder=runtime_holder,
    )
    runtime_holder[0] = runtime
    return runtime
