"""Gateway Skill 查询与演化管理端点 — 受全局 Bearer 鉴权与 Phase 3B 持久化原子门禁保护。

端点：
- GET  /skills              — 列出已注册 Skill；传 `?q=` 时同步检索 active 与 builtin Skill
- GET  /skills/info         — 返回全部已激活 Skill 的健康度摘要
- GET  /skills/{name}/info  — 返回指定 Skill 健康度、近期演化与评估记录
- POST /skills/evolve       — 触发 cycle / skill / capture 演化（严格校验 created_version_id 并脱敏原因）
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field

from engram.backend.agents.mcp.guards.credential_sanitizer import CredentialSanitizer

logger = logging.getLogger(__name__)

_ACCEPTED_DECISIONS = frozenset({"accept", "accept_new_best"})
_SANITIZER = CredentialSanitizer()


class SkillEvolveRequest(BaseModel):
    """POST /skills/evolve 请求体。"""

    mode: Literal["cycle", "skill", "capture"] = "cycle"
    skill_name: str | None = Field(default=None)
    pattern: str | None = Field(default=None)


def _get_mutation_lock(app: FastAPI) -> asyncio.Lock:
    lock = getattr(app.state, "runtime_mutation_lock", None)
    if not isinstance(lock, asyncio.Lock):
        lock = asyncio.Lock()
        app.state.runtime_mutation_lock = lock
    return lock


def _serialize_evolution_record(rec: Any) -> dict[str, Any]:
    gate_decision = str(getattr(rec, "gate_decision", "reject"))
    created_version_id = getattr(rec, "created_version_id", None)
    accepted = gate_decision in _ACCEPTED_DECISIONS and created_version_id is not None

    reason = ""
    if not accepted:
        raw_reason = getattr(rec, "reason", None) or getattr(rec, "failure_reason", None)
        if raw_reason:
            reason = _SANITIZER.sanitize_text(str(raw_reason))
        elif gate_decision in _ACCEPTED_DECISIONS and created_version_id is None:
            reason = "version persistence failed (no created_version_id)"
        else:
            reason = _SANITIZER.sanitize_text(
                f"evolution rejected (gate_decision={gate_decision})"
            )

    return {
        "skill_name": str(getattr(rec, "skill_name", "")),
        "evolution_type": str(getattr(rec, "evolution_type", "")),
        "eval_score": float(getattr(rec, "eval_score", 0.0) or 0.0),
        "gate_decision": gate_decision,
        "created_version_id": created_version_id,
        "accepted": accepted,
        "reason": reason,
    }


def _resolve_evolution_manager(runtime: Any, mgr: Any) -> Any:
    evo = mgr.get_evolution_manager() if hasattr(mgr, "get_evolution_manager") else None
    if evo is not None:
        return evo
    if not hasattr(mgr, "ensure_evolution_manager"):
        return None
    reg = getattr(runtime, "capability_registry", None)
    llm = None
    if reg is not None and hasattr(reg, "get_model"):
        try:
            llm = reg.get_model("researcher")
        except Exception as exc:
            logger.debug("resolve researcher model for skill evolution failed: %s", type(exc).__name__)
            llm = None
    if llm is None:
        raise HTTPException(
            status_code=503,
            detail={
                "detail": "skill evolution unavailable: researcher model not configured",
                "code": "service_unavailable",
            },
        )
    journal = getattr(runtime, "thread_journal", None)
    try:
        return mgr.ensure_evolution_manager(llm=llm, journal=journal)
    except Exception as exc:
        safe = _SANITIZER.sanitize_text(str(exc))
        logger.warning("ensure_evolution_manager failed: %s", safe)
        raise HTTPException(
            status_code=503,
            detail={
                "detail": f"failed to initialize skill evolution: {type(exc).__name__}",
                "code": "service_unavailable",
            },
        ) from exc


def mount_skill_routes(app: FastAPI) -> None:
    """挂载 Skill 查询与演化管理路由。"""

    @app.get("/skills")
    async def list_skills(q: str | None = Query(default=None)) -> dict[str, Any]:
        runtime = getattr(app.state, "runtime", None)
        if runtime is None:
            raise HTTPException(status_code=503, detail="agent runtime not ready")
        mgr = getattr(runtime, "skill_manager", None)
        if mgr is None:
            return {"enabled": False, "skills": []}

        def _query_sync() -> dict[str, Any]:
            raw_skills = list(mgr.list_skills())
            query = (q or "").strip()
            if not query:
                return {
                    "enabled": True,
                    "skills": [
                        {
                            "name": str(s.get("name", "")),
                            "description": str(s.get("description", "")),
                            "source": "active",
                        }
                        for s in raw_skills
                    ],
                }

            q_lower = query.lower()
            seen: set[str] = set()
            matches: list[dict[str, Any]] = []
            for s in raw_skills:
                name = str(s.get("name", ""))
                desc = str(s.get("description", ""))
                if q_lower in name.lower() or q_lower in desc.lower():
                    seen.add(name)
                    matches.append({"name": name, "description": desc, "source": "active"})

            if hasattr(mgr, "search_builtin_skills"):
                for b in mgr.search_builtin_skills(query):
                    b_name = str(b.get("name", ""))
                    if b_name and b_name not in seen:
                        seen.add(b_name)
                        matches.append({
                            "name": b_name,
                            "description": str(b.get("description", "")),
                            "source": f"builtin/{b.get('category', '-')}",
                            "status": "active" if b.get("is_active") else "on-demand",
                        })
            return {"enabled": True, "query": query, "skills": matches}

        try:
            return await asyncio.to_thread(_query_sync)
        except Exception as exc:
            logger.exception("GET /skills failed")
            raise HTTPException(
                status_code=503,
                detail={"detail": f"skill store unavailable: {type(exc).__name__}", "code": "service_unavailable"},
            ) from exc

    @app.get("/skills/info")
    async def list_skills_info() -> dict[str, Any]:
        runtime = getattr(app.state, "runtime", None)
        if runtime is None:
            raise HTTPException(status_code=503, detail="agent runtime not ready")
        mgr = getattr(runtime, "skill_manager", None)
        if mgr is None:
            return {"enabled": False, "items": []}

        def _read_all_info() -> dict[str, Any]:
            from engram.backend.agents.skill.eval.runtime_tracker import RuntimeTracker

            tracker = RuntimeTracker(mgr.store)
            items: list[dict[str, Any]] = []
            for rec in mgr.store.list_active():
                report = tracker.health_report(rec.skill_id)
                lineage = getattr(rec, "lineage", None)
                origin = (
                    str(getattr(lineage, "origin", "") or "")
                    if lineage is not None
                    else str(getattr(rec, "origin", "") or "")
                )
                items.append({
                    "skill_name": report.skill_name or getattr(rec, "name", rec.skill_id),
                    "description": str(getattr(rec, "description", "") or ""),
                    "origin": origin,
                    "enabled": bool(getattr(rec, "enabled", True)),
                    "window_selections": report.window_selections,
                    "effective_rate": report.effective_rate,
                    "applied_rate": report.applied_rate,
                    "completion_rate": report.completion_rate,
                    "fallback_rate": report.fallback_rate,
                    "trend": report.trend,
                })
            return {"enabled": True, "items": items}

        try:
            return await asyncio.to_thread(_read_all_info)
        except Exception as exc:
            logger.exception("GET /skills/info failed")
            raise HTTPException(
                status_code=503,
                detail={"detail": f"skill store unavailable: {type(exc).__name__}", "code": "service_unavailable"},
            ) from exc

    @app.get("/skills/{name}/info")
    async def get_skill_info(name: str) -> dict[str, Any]:
        runtime = getattr(app.state, "runtime", None)
        if runtime is None:
            raise HTTPException(status_code=503, detail="agent runtime not ready")
        mgr = getattr(runtime, "skill_manager", None)
        if mgr is None:
            raise HTTPException(
                status_code=503,
                detail={"detail": "Skill module not enabled", "code": "service_unavailable"},
            )

        def _read_one_info() -> dict[str, Any] | None:
            rec = mgr.store.get_active(name)
            if rec is None:
                return None
            from engram.backend.agents.skill.eval.runtime_tracker import RuntimeTracker

            tracker = RuntimeTracker(mgr.store)
            report = tracker.health_report(rec.skill_id)
            history_rows = (
                mgr.store.get_evolution_history(name, limit=5)
                if hasattr(mgr.store, "get_evolution_history")
                else []
            )
            judgments = (
                mgr.store.get_judgments(rec.skill_id, limit=5)
                if hasattr(mgr.store, "get_judgments")
                else []
            )
            lineage = getattr(rec, "lineage", None)
            origin = (
                str(getattr(lineage, "origin", "") or "")
                if lineage is not None
                else str(getattr(rec, "origin", "") or "")
            )
            generation = (
                int(getattr(lineage, "generation", 0) or 0)
                if lineage is not None
                else int(getattr(rec, "generation", 0) or 0)
            )
            allowed_tools = list(getattr(rec, "allowed_tools", ()) or ())
            return {
                "skill_name": report.skill_name or getattr(rec, "name", name),
                "description": str(getattr(rec, "description", "") or ""),
                "origin": origin,
                "generation": generation,
                "allowed_tools": allowed_tools,
                "enabled": bool(getattr(rec, "enabled", True)),
                "window_selections": report.window_selections,
                "effective_rate": report.effective_rate,
                "applied_rate": report.applied_rate,
                "completion_rate": report.completion_rate,
                "fallback_rate": report.fallback_rate,
                "trend": report.trend,
                "advice": report.advice,
                "recent_evolutions": [
                    {
                        "gate_decision": row["gate_decision"],
                        "evolution_type": row["evolution_type"],
                        "trigger": row["trigger"],
                        "eval_score": float(row["eval_score"]),
                        "timestamp": row["timestamp"],
                    }
                    for row in history_rows
                ],
                "recent_evals": [
                    {
                        "skill_applied": bool(j.skill_applied),
                        "task_id": j.task_id,
                        "timestamp": j.timestamp,
                        "deviation_note": j.deviation_note,
                    }
                    for j in judgments
                ],
            }

        try:
            data = await asyncio.to_thread(_read_one_info)
        except Exception as exc:
            logger.exception("GET /skills/%s/info failed", name)
            raise HTTPException(
                status_code=503,
                detail={"detail": f"skill store unavailable: {type(exc).__name__}", "code": "service_unavailable"},
            ) from exc

        if data is None:
            raise HTTPException(status_code=404, detail=f"Skill not found: {name}")
        return data

    @app.post("/skills/evolve")
    async def evolve_skills(payload: SkillEvolveRequest) -> dict[str, Any]:
        runtime = getattr(app.state, "runtime", None)
        if runtime is None:
            raise HTTPException(status_code=503, detail="agent runtime not ready")
        mgr = getattr(runtime, "skill_manager", None)
        if mgr is None:
            raise HTTPException(
                status_code=503,
                detail={
                    "detail": "Skill module not enabled (ENGRAM_SKILL_ENABLED=true)",
                    "code": "service_unavailable",
                },
            )

        if payload.mode == "skill" and not (payload.skill_name or "").strip():
            raise HTTPException(
                status_code=422,
                detail={"detail": "skill_name is required when mode='skill'", "code": "invalid_request"},
            )
        if payload.mode == "capture" and not (payload.pattern or "").strip():
            raise HTTPException(
                status_code=422,
                detail={"detail": "pattern is required when mode='capture'", "code": "invalid_request"},
            )

        lock = _get_mutation_lock(app)
        async with lock:
            evo = await asyncio.to_thread(_resolve_evolution_manager, runtime, mgr)
            if evo is None:
                raise HTTPException(
                    status_code=503,
                    detail={
                        "detail": "Skill evolution not enabled (ENGRAM_SKILL_EVOLVE_ENABLED=true)",
                        "code": "service_unavailable",
                    },
                )
            try:
                if payload.mode == "cycle":
                    records = await asyncio.to_thread(evo.run_cycle)
                    serialized = [_serialize_evolution_record(r) for r in records]
                    return {
                        "mode": "cycle",
                        "records": serialized,
                        "processed": len(serialized),
                    }

                if payload.mode == "capture":
                    cap_name = (payload.skill_name or "").strip()
                    pattern = (payload.pattern or "").strip()
                    rec = await asyncio.to_thread(evo.capture_skill, pattern, cap_name)
                    out = _serialize_evolution_record(rec)
                    out["mode"] = "capture"
                    return out

                target_name = (payload.skill_name or "").strip()
                rec = await asyncio.to_thread(evo.evolve_skill, target_name)
                out = _serialize_evolution_record(rec)
                out["mode"] = "skill"
                return out
            except ValueError as exc:
                raise HTTPException(
                    status_code=404,
                    detail={"detail": _SANITIZER.sanitize_text(str(exc)), "code": "not_found"},
                ) from exc
            except HTTPException:
                raise
            except Exception as exc:
                logger.exception("POST /skills/evolve failed (mode=%s)", payload.mode)
                raise HTTPException(
                    status_code=503,
                    detail={
                        "detail": f"skill evolution failed: {type(exc).__name__}",
                        "code": "service_unavailable",
                    },
                ) from exc
