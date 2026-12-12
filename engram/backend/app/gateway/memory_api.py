"""记忆查询只读端点 — GET /memory/stats、GET /memory/traces，
记忆清除端点 — DELETE /memory/traces（memory-management-ui）。

gateway-client-api / 记忆查询（design.md 决策 6）：只读包装
TieredMemoryStore（layer_of/iter_views），不新建记忆后端。

- 过滤：user / 文本 / 类型 / 强度 / 遗忘 / 层
- 每条结果：MemoryTraceView（含 hot/cold 层与 forgotten 标记）
- stats：hot / cold / forgotten / consolidation 数量
- 记忆未启用（ENGRAM_MEMORY_USE 为空）→ 503 明确提示
- 跨用户：user_id 过滤按 trace metadata 归属（无 metadata 视为 default）

DELETE /memory/traces（清除能力，spec specs/memory-clearance）：
- 三档粒度：trace_id（单条）/ user_id+thread_id（thread）/ user_id（user）
- preview=true 只返回将删计数（与删除同一套定位谓词，design.md 决策 4）
- 硬删除：hot+cold 同删，不可逆；删除事件写 journal 留痕（不含正文）
- 不提供"全部清空"粒度（spec MUST NOT）
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query
from langchain_core.messages import AIMessage, HumanMessage
from pydantic import BaseModel, Field

from engram.backend.agents.memory.schema import MemoryType
from engram.backend.app.gateway.views import MemoryTraceView, memory_trace_view_from

logger = logging.getLogger(__name__)


class MemoryTraceCreateRequest(BaseModel):
    """POST /memory/traces 请求体。"""

    content: str
    type: Literal["episodic", "semantic", "procedural"] = "episodic"
    importance: float = Field(default=0.7, ge=0.0, le=1.0)
    user_id: str = "default-user"
    thread_id: str | None = None


class MemoryConsolidateRequest(BaseModel):
    """POST /memory/consolidate 请求体。"""

    session_id: str | None = None
    user_id: str = "default-user"
    force: bool = True


class MemoryConsolidateResponse(BaseModel):
    """POST /memory/consolidate 响应体。"""

    encoded_count: int = 0
    encoded_ids: list[str] = Field(default_factory=list)
    consolidated: int = 0
    cooled_count: int = 0
    stats: dict[str, Any] = Field(default_factory=dict)


class MemorySaveTurnsRequest(BaseModel):
    """POST /memory/save-turns 请求体。"""

    session_id: str
    turns: int = Field(default=1, ge=1, le=20)
    user_id: str = "default-user"


_INJECTED_HUMAN_NAMES = frozenset({
    "memory_recall",
    "loop_detection",
    "tool_failure_summary",
    "round_budget",
})


def _is_real_human_message(msg: Any) -> bool:
    is_human = isinstance(msg, HumanMessage) or getattr(msg, "type", None) == "human"
    return is_human and getattr(msg, "name", None) not in _INJECTED_HUMAN_NAMES


def _is_ai_message(msg: Any) -> bool:
    return isinstance(msg, AIMessage) or getattr(msg, "type", None) == "ai"


def _message_text(msg: Any) -> str:
    content = getattr(msg, "content", "")
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("text"):
                parts.append(str(item["text"]))
            elif isinstance(item, str):
                parts.append(item)
        text = " ".join(parts)
    else:
        text = str(content or "")
    return " ".join(text.split()).strip()


def _select_last_turns(raw_msgs: list[Any], turns: int) -> tuple[list[Any], int]:
    """Slice the last `turns` real user-assistant turns from graph messages."""
    real_human_indices = [i for i, m in enumerate(raw_msgs) if _is_real_human_message(m)]
    if real_human_indices:
        actual_turns = min(turns, len(real_human_indices))
        start_idx = real_human_indices[-actual_turns]
        return list(raw_msgs[start_idx:]), actual_turns
    ai_msgs = [m for m in raw_msgs if _is_ai_message(m)]
    if ai_msgs:
        actual_turns = min(turns, len(ai_msgs))
        return list(ai_msgs[-actual_turns:]), actual_turns
    return [], 0


def _synthesize_turn_summary(selected_msgs: list[Any], turns: int) -> str:
    """Synthesize a concise summary (~600 chars) from the selected turns."""
    pairs: list[tuple[str | None, str]] = []
    pending_user: str | None = None
    for msg in selected_msgs:
        if _is_real_human_message(msg):
            text = _message_text(msg)
            if text:
                pending_user = text
        elif _is_ai_message(msg):
            text = _message_text(msg)
            if text:
                pairs.append((pending_user, text))
                pending_user = None

    snippets: list[str] = []
    for user_text, ai_text in pairs[-turns:]:
        if user_text:
            snippets.append(f"Q: {user_text[:180]} | A: {ai_text}")
        else:
            snippets.append(ai_text)

    if not snippets:
        for msg in selected_msgs:
            if _is_real_human_message(msg):
                text = _message_text(msg)
                if text:
                    snippets.append(text)

    summary = "\n".join(snippets).strip()
    if len(summary) > 600:
        summary = summary[:597].rstrip() + "..."
    return summary


def _resolve_memory_worker(runtime: Any, manager: Any) -> Any:
    """Return runtime.memory_worker if available, else construct a temporary MemoryWorker."""
    from engram.backend.agents.memory.worker import MemoryWorker

    worker = getattr(runtime, "memory_worker", None) if runtime is not None else None
    if worker is not None and hasattr(worker, "consolidate_now") and hasattr(worker, "_extract_and_encode"):
        return worker
    researcher_model = None
    reg = getattr(runtime, "capability_registry", None) if runtime is not None else None
    if reg is not None and hasattr(reg, "get_model"):
        try:
            researcher_model = reg.get_model("researcher")
        except Exception:
            researcher_model = None
    return MemoryWorker(manager, researcher_model)


def _compute_memory_stats(store: Any, user_id: str | None) -> dict[str, Any]:
    """统计指定 user_id（或全量）的 hot/cold/active/fading/forgotten/consolidation 与类型计数。"""
    from engram.backend.app.gateway.views import derive_memory_status

    stats: dict[str, Any] = {
        "hot": 0,
        "cold": 0,
        "active": 0,
        "fading": 0,
        "forgotten": 0,
        "consolidation": 0,
        "total": 0,
        "tiered": hasattr(store, "layer_of") and callable(getattr(store, "layer_of", None)),
        "by_type": {"episodic": 0, "semantic": 0, "procedural": 0},
    }
    views = _all_views(store)
    for trace, layer in views:
        if user_id is not None and _user_of(trace) != user_id:
            continue
        stats["total"] += 1
        if layer == "hot":
            stats["hot"] += 1
        elif layer == "cold":
            stats["cold"] += 1
        metadata = getattr(trace, "metadata", None) or {}
        if metadata.get("forgotten"):
            stats["forgotten"] += 1
        if metadata.get("consolidated_from") is not None:
            stats["consolidation"] += 1
        st = derive_memory_status(trace)
        if st == "active":
            stats["active"] += 1
        elif st == "fading":
            stats["fading"] += 1
        t = getattr(trace, "type", None)
        t_val = getattr(t, "value", str(t))
        if t_val in stats["by_type"]:
            stats["by_type"][t_val] += 1
    return stats


def _memory_store(app) -> Any:
    """runtime → memory provider → store；未启用/runtime 缺 → None。"""
    runtime = getattr(app.state, "runtime", None)
    if runtime is None:
        return None
    registry = getattr(runtime, "capability_registry", None)
    provider = getattr(registry, "memory_provider", None)
    if provider is None:
        return None
    try:
        return provider.store()
    except Exception:
        return None


def _memory_provider(app) -> Any:
    """runtime → capability_registry → memory provider；缺 → None。"""
    runtime = getattr(app.state, "runtime", None)
    if runtime is None:
        return None
    registry = getattr(runtime, "capability_registry", None)
    return getattr(registry, "memory_provider", None)


def _emit_memory_journal(app, event: str, payload: dict) -> None:
    """删除留痕：经 provider.manager 的 journal 回调发事件（不含记忆正文）。

    journal 回调不可用（记忆侧 journal 未注入）时降级为结构化日志，
    不阻断删除主流程。
    """
    provider = _memory_provider(app)
    manager_factory = getattr(provider, "manager", None)
    emit = None
    if callable(manager_factory):
        try:
            emit = getattr(manager_factory(), "_emit_journal", None)
        except Exception:
            emit = None
    if callable(emit):
        try:
            emit(event, payload)
            return
        except Exception:
            logger.warning("memory journal emit failed for %s", event, exc_info=True)
    logger.info("memory %s %s", event, payload)


def _thread_of(trace: Any) -> str:
    """trace 的归属 thread（与各 store _partition_of 同语义）。"""
    metadata = getattr(trace, "metadata", None) or {}
    thread_id = metadata.get("thread_id")
    if thread_id:
        return str(thread_id)
    source = getattr(trace, "source", None) or ""
    if source.startswith("worker:"):
        return source.split(":")[1]
    return "default"


def _partition_ids_of(store: Any, user_id: str, thread_id: str | None) -> list[str]:
    """分区定位（预览/删除同一谓词，design.md 决策 4）。

    store 有 list_partition 原语则直接用（与 remove_partition 同谓词）；
    否则按与 store _partition_of 同语义的谓词过滤全量视图。
    """
    lister = getattr(store, "list_partition", None)
    if callable(lister):
        return list(lister(user_id, thread_id))
    out: list[str] = []
    for trace, _layer in _all_views(store):
        if _user_of(trace) != user_id:
            continue
        if thread_id is not None and _thread_of(trace) != thread_id:
            continue
        out.append(trace.id)
    return out


def _exists(store: Any, trace_id: str) -> bool:
    """无副作用存在探测：layer_of（hot/cold 标注）优先，回退 get。

    不静默吞掉底层存储异常（如 PG 冷层不可达），让端点显式返回 503 而非误报 404。
    """
    layer_of = getattr(store, "layer_of", None)
    if callable(layer_of):
        return layer_of(trace_id) is not None
    return store.get(trace_id) is not None


def _layer_of(store: Any, trace_id: str) -> str | None:
    """层标注：TieredMemoryStore 有 layer_of 则用之，否则 None。"""
    layer_of = getattr(store, "layer_of", None)
    if callable(layer_of):
        try:
            return layer_of(trace_id)
        except Exception:
            return None
    return None


def _view_of(store: Any, trace: Any, layer: str | None = None) -> MemoryTraceView:
    """层标注优先用已算好的 layer（_all_views 一趟带出——review performance：
    每条单独 layer_of 是 2 次远程 GET，且 Redis get 会续命热层）。"""
    if layer is None:
        layer = _layer_of(store, trace.id)
    return memory_trace_view_from(trace, layer=layer)


def _user_of(trace: Any) -> str:
    """trace 的归属用户。

    review medium：sentinel 必须与网关默认会话用户一致（"default-user"，
    SessionCreateRequest/registry 同款）——此前用 "default"，
    默认用户的查询会把旧 trace 全部过滤掉。
    """
    metadata = getattr(trace, "metadata", None) or {}
    return str(metadata.get("user_id") or "default-user")


def _matches(
    trace: Any,
    *,
    user_id: str | None,
    q: str | None,
    type_filter: str | None,
    min_strength: float,
    forgotten: bool | None,
) -> bool:
    if user_id is not None and _user_of(trace) != user_id:
        return False
    if q:
        content = getattr(trace, "content", "") or ""
        if q.lower() not in content.lower():
            return False
    if type_filter is not None:
        t = getattr(trace, "type", None)
        t_value = getattr(t, "value", str(t))
        if t_value != type_filter:
            return False
    if float(getattr(trace, "strength", 0.0)) < min_strength:
        return False
    metadata = getattr(trace, "metadata", None) or {}
    is_forgotten = bool(metadata.get("forgotten", False))
    if forgotten is not None and is_forgotten != forgotten:
        return False
    return True


def mount_memory_routes(app: FastAPI) -> None:
    """记忆查询端点挂载（main.create_app 内调用）。"""

    @app.get("/memory/stats")
    def memory_stats(user_id: str | None = Query(default=None)) -> dict:
        store = _memory_store(app)
        if store is None:
            raise HTTPException(
                status_code=503,
                detail="memory not configured (set ENGRAM_MEMORY_USE and Redis/PG)",
            )
        try:
            return _compute_memory_stats(store, user_id)
        except Exception as exc:
            logger.exception("memory stats query failed")
            raise HTTPException(
                status_code=503,
                detail=f"memory backend unavailable: {type(exc).__name__}",
            ) from exc

    @app.get("/memory/recall")
    def recall_memory(
        q: str = Query(..., min_length=1),
        user_id: str | None = Query(default=None),
        top_k: int = Query(default=5, ge=1, le=50),
        type_: Literal["episodic", "semantic", "procedural"] | None = Query(default=None, alias="type"),
        min_strength: float = Query(default=0.0, ge=0.0, le=1.0),
    ) -> dict[str, Any]:
        """只读模拟召回诊断端点（reinforce=False，不修改访问计数/强度）。"""
        provider = _memory_provider(app)
        store = _memory_store(app)
        if provider is None or store is None:
            raise HTTPException(
                status_code=503,
                detail="memory not configured (set ENGRAM_MEMORY_USE and Redis/PG)",
            )
        retriever_factory = getattr(provider, "retriever", None)
        if not callable(retriever_factory):
            raise HTTPException(status_code=503, detail="memory retriever unavailable")
        try:
            retriever = retriever_factory()
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail=f"memory retriever unavailable: {type(exc).__name__}",
            ) from exc

        from engram.backend.agents.memory.types import MemoryQuery

        query_text = q.strip()
        if not query_text:
            raise HTTPException(status_code=400, detail="q must not be empty")
        try:
            results = retriever.retrieve(
                MemoryQuery(
                    text=query_text,
                    top_k=top_k,
                    type_filter=MemoryType(type_) if type_ is not None else None,
                    min_strength=min_strength,
                    user_id=user_id,
                    reinforce=False,
                )
            )
        except Exception as exc:
            logger.exception("memory recall query failed")
            raise HTTPException(
                status_code=503,
                detail=f"memory backend unavailable: {type(exc).__name__}",
            ) from exc

        items: list[dict[str, Any]] = []
        for r in results:
            view = _view_of(store, r.trace).model_dump()
            view["score"] = round(float(r.score), 4)
            view["similarity"] = round(float(r.similarity), 4)
            view["strength"] = round(float(r.strength), 4)
            items.append(view)
        return {"query": query_text, "count": len(items), "items": items}

    @app.post("/memory/traces", response_model=MemoryTraceView)
    def create_memory_trace(payload: MemoryTraceCreateRequest) -> MemoryTraceView:
        provider = _memory_provider(app)
        store = _memory_store(app)
        if provider is None or store is None:
            raise HTTPException(
                status_code=503,
                detail="memory not configured (set ENGRAM_MEMORY_USE and Redis/PG)",
            )
        cleaned = (payload.content or "").strip()
        if not cleaned:
            raise HTTPException(status_code=400, detail="content must not be empty")

        effective_user = payload.user_id or "default-user"
        metadata: dict[str, Any] = {"user_id": effective_user}
        if payload.thread_id:
            metadata["thread_id"] = payload.thread_id
        try:
            manager = provider.manager()
            trace = manager.encode(
                content=cleaned,
                type=MemoryType(payload.type),
                importance=payload.importance,
                source="manual",
                metadata=metadata,
            )
            return _view_of(store, trace)
        except Exception as exc:
            logger.exception("manual memory encode failed")
            raise HTTPException(
                status_code=503,
                detail=f"memory backend unavailable: {type(exc).__name__}",
            ) from exc

    @app.post("/memory/consolidate", response_model=MemoryConsolidateResponse)
    async def consolidate_memory(payload: MemoryConsolidateRequest) -> MemoryConsolidateResponse:
        provider = _memory_provider(app)
        store = _memory_store(app)
        if provider is None or store is None:
            raise HTTPException(
                status_code=503,
                detail="memory not configured (set ENGRAM_MEMORY_USE and Redis/PG)",
            )
        try:
            manager = provider.manager()
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail=f"memory manager unavailable: {type(exc).__name__}",
            ) from exc

        runtime = getattr(app.state, "runtime", None)
        effective_user_id = payload.user_id or "default-user"
        thread_id = "manual"
        messages: list[Any] = []

        if payload.session_id:
            session_reg = getattr(app.state, "session_registry", None)
            session = session_reg.get(payload.session_id) if session_reg is not None else None
            if session is None:
                raise HTTPException(status_code=404, detail="session not found")
            thread_id = str(session.thread_id or "manual")
            if "user_id" not in payload.model_fields_set and getattr(session, "user_id", None):
                effective_user_id = str(session.user_id)

            leader = getattr(runtime, "leader_agent", None) if runtime is not None else None
            graph = getattr(leader, "graph", None) if leader is not None else None
            if graph is not None and hasattr(graph, "aget_state"):
                try:
                    snap = await graph.aget_state({"configurable": {"thread_id": thread_id}})
                    values = getattr(snap, "values", None) or {}
                    raw_msgs = values.get("messages") or []
                    messages = list(raw_msgs[-12:])
                except Exception as exc:
                    logger.debug("aget_state failed for thread %s: %s", thread_id, exc)

        from engram.backend.agents.memory.worker import MemoryTask

        worker = _resolve_memory_worker(runtime, manager)

        task = MemoryTask(
            thread_id=thread_id,
            messages=messages,
            turn_count=0,
            user_id=effective_user_id,
        )
        try:
            result = await asyncio.to_thread(worker.consolidate_now, task, force=payload.force)
            stats = await asyncio.to_thread(_compute_memory_stats, store, effective_user_id)
        except Exception as exc:
            logger.exception("manual memory consolidation failed")
            raise HTTPException(
                status_code=503,
                detail=f"memory consolidation failed: {type(exc).__name__}",
            ) from exc

        return MemoryConsolidateResponse(
            encoded_count=int(result.get("encoded_count", 0)),
            encoded_ids=list(result.get("encoded_ids") or []),
            consolidated=int(result.get("consolidated", 0)),
            cooled_count=int(result.get("cooled_count", 0) or 0),
            stats=stats,
        )

    @app.post("/memory/save-turns")
    async def save_memory_turns(payload: MemorySaveTurnsRequest) -> dict[str, Any]:
        provider = _memory_provider(app)
        store = _memory_store(app)
        if provider is None or store is None:
            raise HTTPException(
                status_code=503,
                detail="memory not configured (set ENGRAM_MEMORY_USE and Redis/PG)",
            )
        try:
            manager = provider.manager()
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail=f"memory manager unavailable: {type(exc).__name__}",
            ) from exc

        session_reg = getattr(app.state, "session_registry", None)
        session = session_reg.get(payload.session_id) if session_reg is not None else None
        if session is None:
            raise HTTPException(status_code=404, detail="session not found")

        thread_id = str(session.thread_id or "manual")
        effective_user_id = payload.user_id or "default-user"
        if "user_id" not in payload.model_fields_set and getattr(session, "user_id", None):
            effective_user_id = str(session.user_id)

        runtime = getattr(app.state, "runtime", None)
        raw_msgs: list[Any] = []
        leader = getattr(runtime, "leader_agent", None) if runtime is not None else None
        graph = getattr(leader, "graph", None) if leader is not None else None
        if graph is not None and hasattr(graph, "aget_state"):
            try:
                snap = await graph.aget_state({"configurable": {"thread_id": session.thread_id}})
                values = getattr(snap, "values", None) or {}
                raw_msgs = list(values.get("messages") or [])
            except Exception as exc:
                logger.debug("aget_state failed for thread %s: %s", thread_id, exc)

        selected_msgs, actual_turns = _select_last_turns(raw_msgs, payload.turns)
        if not selected_msgs:
            try:
                stats = await asyncio.to_thread(_compute_memory_stats, store, effective_user_id)
            except Exception as exc:
                logger.exception("memory stats query failed")
                raise HTTPException(
                    status_code=503,
                    detail=f"memory backend unavailable: {type(exc).__name__}",
                ) from exc
            return {
                "saved_count": 0,
                "saved_ids": [],
                "turns_scanned": 0,
                "stats": stats,
            }

        from engram.backend.agents.memory.worker import MemoryTask

        worker = _resolve_memory_worker(runtime, manager)
        task = MemoryTask(
            thread_id=thread_id,
            messages=selected_msgs,
            turn_count=actual_turns,
            user_id=effective_user_id,
        )
        try:
            ids = list(await asyncio.to_thread(worker._extract_and_encode, task) or [])
            if not ids:
                summary = _synthesize_turn_summary(selected_msgs, actual_turns)
                if summary:
                    trace = await asyncio.to_thread(
                        manager.encode,
                        content=summary,
                        type=MemoryType.EPISODIC,
                        importance=0.7,
                        source=f"manual_turns:{thread_id}",
                        metadata={"user_id": effective_user_id, "thread_id": thread_id},
                    )
                    ids = [trace.id]
            stats = await asyncio.to_thread(_compute_memory_stats, store, effective_user_id)
        except Exception as exc:
            logger.exception("manual save-turns failed")
            raise HTTPException(
                status_code=503,
                detail=f"memory save-turns failed: {type(exc).__name__}",
            ) from exc

        return {
            "saved_count": len(ids),
            "saved_ids": ids,
            "turns_scanned": actual_turns,
            "stats": stats,
        }

    @app.get("/memory/traces", response_model=list[MemoryTraceView])
    def memory_traces(
        user_id: str | None = Query(default=None),
        q: str | None = Query(default=None),
        type: str | None = Query(default=None),
        status: str | None = Query(default=None),
        min_strength: float = Query(default=0.0, ge=0.0, le=1.0),
        forgotten: bool | None = Query(default=None),
        layer: str | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> list[MemoryTraceView]:
        from engram.backend.app.gateway.views import derive_memory_status

        store = _memory_store(app)
        if store is None:
            raise HTTPException(
                status_code=503,
                detail="memory not configured (set ENGRAM_MEMORY_USE and Redis/PG)",
            )
        out: list[MemoryTraceView] = []
        try:
            views = _all_views(store)
        except Exception as exc:
            logger.exception("memory traces query failed")
            raise HTTPException(
                status_code=503,
                detail=f"memory backend unavailable: {exc.__class__.__name__}",
            ) from exc
        for trace, trace_layer in views:
            if not _matches(
                trace, user_id=user_id, q=q, type_filter=type,
                min_strength=min_strength, forgotten=forgotten,
            ):
                continue
            if status is not None and derive_memory_status(trace) != status:
                continue
            if layer is not None and (trace_layer or "") != layer:
                continue
            out.append(_view_of(store, trace, trace_layer))
            if len(out) >= limit:
                break
        return out

    @app.delete("/memory/traces")
    def delete_memory_traces(
        trace_id: str | None = Query(default=None),
        user_id: str | None = Query(default=None),
        thread_id: str | None = Query(default=None),
        preview: bool = Query(default=False),
    ) -> dict:
        """记忆清除（硬删除，spec specs/memory-clearance）。

        - trace_id：单条；user_id+thread_id：thread 粒度；user_id：user 粒度
        - preview=true：只返回将删计数，不调用删除原语
        - 不提供"全部清空"粒度（user_id 缺省时不构成任何删除操作）
        """
        store = _memory_store(app)
        if store is None:
            raise HTTPException(
                status_code=503,
                detail="memory not configured (set ENGRAM_MEMORY_USE and Redis/PG)",
            )

        # ---- 单条粒度 ----
        if trace_id is not None:
            if user_id is not None or thread_id is not None:
                raise HTTPException(
                    status_code=400,
                    detail="trace_id granularity is single-trace;"
                           " do not combine with user_id/thread_id",
                )
            try:
                found = _exists(store, trace_id)
            except Exception as exc:
                logger.exception("memory existence check failed for %s", trace_id)
                raise HTTPException(
                    status_code=503,
                    detail=f"memory backend unavailable: {type(exc).__name__}",
                ) from exc
            if preview:
                count = 1 if found else 0
                return {"grain": "trace", "preview": True,
                        "count": count, "trace_id": trace_id}
            if not found:
                raise HTTPException(
                    status_code=404,
                    detail=f"memory trace not found: {trace_id}",
                )
            try:
                store.remove(trace_id)
            except Exception as exc:
                logger.exception("memory remove failed for %s", trace_id)
                raise HTTPException(
                    status_code=503,
                    detail=f"memory remove failed: {type(exc).__name__}",
                ) from exc
            _emit_memory_journal(app, "memory.remove.trace", {
                "grain": "trace", "trace_id": trace_id, "deleted": 1,
            })
            return {"grain": "trace", "preview": False,
                    "deleted": 1, "trace_id": trace_id}

        # ---- thread / user 粒度 ----
        if user_id is None:
            raise HTTPException(
                status_code=400,
                detail="specify trace_id (single), or user_id"
                       " (optionally with thread_id) for partition clearance",
            )
        grain = "thread" if thread_id is not None else "user"
        scope_note = (
            "按 thread 清除仅移除首次诞生于该 thread 的记忆（跨 thread 重复内容归属首次沉淀的 thread）。"
            if grain == "thread"
            else None
        )
        try:
            ids = _partition_ids_of(store, user_id, thread_id)
        except Exception as exc:
            logger.exception(
                "memory partition lookup failed (user=%s thread=%s)",
                user_id,
                thread_id,
            )
            raise HTTPException(
                status_code=503,
                detail=f"memory backend unavailable: {type(exc).__name__}",
            ) from exc
        if preview:
            payload: dict[str, Any] = {
                "grain": grain,
                "preview": True,
                "count": len(ids),
                "trace_ids": ids[:500],
                "user_id": user_id,
                "thread_id": thread_id,
            }
            if scope_note is not None:
                payload["scope_note"] = scope_note
            return payload

        remover = getattr(store, "remove_partition", None)
        if callable(remover):
            try:
                removed = list(remover(user_id, thread_id))
            except Exception as exc:
                logger.exception("partition remove failed (user=%s thread=%s)", user_id, thread_id)
                raise HTTPException(
                    status_code=503,
                    detail=f"memory partition remove failed: {type(exc).__name__}",
                ) from exc
        else:
            # store 无分区原语：按同一谓词逐条 remove（最终一致）
            removed = []
            for tid in ids:
                try:
                    store.remove(tid)
                    removed.append(tid)
                except Exception:
                    logger.warning("partition remove failed for %s", tid,
                                   exc_info=True)
        _emit_memory_journal(app, "memory.remove.partition", {
            "grain": grain, "user_id": user_id,
            "thread_id": thread_id, "deleted": len(removed),
        })
        result_payload: dict[str, Any] = {
            "grain": grain,
            "preview": False,
            "deleted": len(removed),
            "trace_ids": removed[:500],
            "user_id": user_id,
            "thread_id": thread_id,
        }
        if scope_note is not None:
            result_payload["scope_note"] = scope_note
        return result_payload


def _all_views(store: Any) -> list[tuple[Any, str | None]]:
    """全量 (trace, layer) 视图——iter_views 一趟带层；否则 list_all + 逐条标注。

    不静默吞掉底层存储异常（如 PG 不可达），让查询端点显式映射为 HTTP 503。
    """
    iter_views = getattr(store, "iter_views", None)
    if callable(iter_views):
        return list(iter_views())
    return [(trace, _layer_of(store, trace.id)) for trace in store.list_all()]
