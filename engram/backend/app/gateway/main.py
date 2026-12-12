"""FastAPI 网关应用 — ASGI 入口，落在预留的 gateway 包。

startup（lifespan）做一次性重引导：模型路由 / MCP / 技能等重活
只在启动期做一次，请求处理路径零重建。runtime_factory 可注入，
测试传 stub 避免真实 provider/网络。

启动：uvicorn engram.backend.app.gateway.main:app
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path as _Path
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from engram.backend.agents.runtime.checkpointer import (
    reset_checkpointer,
    set_checkpointer,
)
from engram.backend.agents.runtime.pg_checkpointer import (
    close_pg_checkpointer,
    create_pg_checkpointer,
    pg_dsn_from_env,
)
from engram.backend.agents.runtime.sqlite_checkpointer import (
    close_sqlite_checkpointer,
    create_sqlite_checkpointer,
)
from engram.backend.app.bootstrap import AppRuntime, bootstrap_runtime
from engram.backend.app.gateway.auth import (
    GatewayAuthMiddleware,
    resolve_auth_config,
)
from engram.backend.app.gateway.execution_api import mount_execution_routes
from engram.backend.app.gateway.memory_api import mount_memory_routes
from engram.backend.app.gateway.registry import SessionRegistry
from engram.backend.app.gateway.status_api import mount_status_routes
from engram.backend.app.gateway.stream_buffer import RunExecutionRegistry
from engram.backend.app.schemas.sessions import SessionCreateRequest, SessionResponse

# 与 CLI 同款：从项目根加载 .env（uvicorn 不读它——README 的
# pip 快速开始路线要求网关进程自己拿 DEEPSEEK_API_KEY 等配置）
load_dotenv(_Path(__file__).resolve().parents[4] / ".env")  # parents: gateway/app/backend/engram/项目根

logger = logging.getLogger(__name__)


def create_app(
    runtime_factory: Callable[[], AppRuntime] | None = None,
    *,
    bind_host: str | None = None,
    auth_token: str | None = None,
    instance_id: str | None = None,
) -> FastAPI:
    """构建网关应用。

    runtime_factory=None → 生产路径用 bootstrap_runtime；
    测试注入 stub 工厂（lifespan 调用一次，供后续 chat/research 端点用）。
    SessionRegistry 在构造期创建（轻量纯内存），不依赖 lifespan 触发——
    不进 with 块的 TestClient 也能正常服务会话 CRUD。
    """
    factory = runtime_factory or bootstrap_runtime

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # 持久 checkpointer：PG DSN 配置时建 AsyncPostgresSaver（不可达直接报错，
        # 绝不静默切回 SQLite）；未配 PG 时建本地 AsyncSqliteSaver（.engram/checkpoints.db）。
        import os

        pg_saver = None
        sqlite_saver = None
        dsn = pg_dsn_from_env()
        if dsn:
            pg_saver = await create_pg_checkpointer(dsn)
            set_checkpointer(pg_saver)
        else:
            cp_path = os.environ.get("ENGRAM_CHECKPOINT_SQLITE_PATH", "").strip() or None
            if cp_path is None and os.environ.get("ENGRAM_GATEWAY_DB", "").strip() == "memory":
                cp_path = ":memory:"
            sqlite_saver = await create_sqlite_checkpointer(cp_path)
            set_checkpointer(sqlite_saver)

        # 统一 RunStore 持久层与 PG SessionStore：PG DSN 配置时严格走 Postgres
        # （sessions + runs + checkpoints 全部落 PG，不可达直接报错，绝不静默降级），
        # 未配 PG 时走本地单写入者 SQLite（.engram/gateway.db + .engram/checkpoints.db）。
        # 保留 previous_registry 以便启动失败或重复进入 lifespan 时安全回滚，绝不误关旧 store。
        run_store: Any = None
        pg_session_store: Any = None
        previous_registry = app.state.session_registry
        runs_dsn = (
            os.environ.get("ENGRAM_RUNS_PG_DSN", "").strip()
            or dsn
        )
        try:
            if dsn and os.environ.get("ENGRAM_GATEWAY_DB", "").strip() != "memory":
                from engram.backend.app.gateway.session_store import PGSessionStore

                pg_session_store = await asyncio.to_thread(PGSessionStore, dsn)
                app.state.session_registry = SessionRegistry(store=pg_session_store)

            if runs_dsn:
                from engram.backend.agents.runtime.pg_run_store import PGRunStore

                run_store = await asyncio.to_thread(PGRunStore, runs_dsn)
            else:
                from engram.backend.agents.runtime.run_store import (
                    SqliteRunStore,
                    default_sqlite_runs_path,
                )

                run_store = await asyncio.to_thread(
                    SqliteRunStore, default_sqlite_runs_path(),
                )
            # 启动自愈：将上次异常退出遗留的 running 运行统一标为 error
            if run_store is not None and hasattr(run_store, "mark_stale_running_as_error"):
                await asyncio.to_thread(
                    run_store.mark_stale_running_as_error, "gateway_restarted",
                )
        except Exception:
            app.state.session_registry = previous_registry
            if pg_session_store is not None:
                await asyncio.to_thread(pg_session_store.close)
            if run_store is not None:
                await asyncio.to_thread(run_store.close)
            if pg_saver is not None:
                await close_pg_checkpointer(pg_saver)
            if sqlite_saver is not None:
                await close_sqlite_checkpointer(sqlite_saver)
            reset_checkpointer()
            raise

        app.state.run_store = run_store
        try:
            # 一次性重引导：重活（模型路由、MCP、技能）只发生在这里。
            runtime = factory()
            run_mgr = getattr(runtime, "run_manager", None)
            if run_mgr is not None and hasattr(run_mgr, "set_run_store"):
                run_mgr.set_run_store(run_store)
            app.state.runtime = runtime
            yield
        finally:
            app.state.session_registry = previous_registry
            if pg_session_store is not None:
                await asyncio.to_thread(pg_session_store.close)
            if run_store is not None:
                await asyncio.to_thread(run_store.close)
            if pg_saver is not None:
                await close_pg_checkpointer(pg_saver)
            if sqlite_saver is not None:
                await close_sqlite_checkpointer(sqlite_saver)
            reset_checkpointer()

    app = FastAPI(
        title="Engram Gateway",
        description="长期记忆研究 Agent 服务网关（Phase 2 正式统一执行与查询 API）。",
        version="0.2.0",
        lifespan=lifespan,
    )

    _ERROR_CODES = {
        400: "invalid_request",
        401: "unauthorized",
        403: "forbidden",
        404: "not_found",
        409: "conflict",
        422: "validation_error",
        503: "service_unavailable",
    }

    @app.exception_handler(HTTPException)
    async def _http_exception_envelope(_request: Request, exc: HTTPException) -> JSONResponse:
        if isinstance(exc.detail, dict) and "code" in exc.detail:
            body = dict(exc.detail)
            body.setdefault("detail", body.get("code"))
        else:
            body = {
                "detail": exc.detail,
                "code": _ERROR_CODES.get(exc.status_code, "gateway_error"),
            }
        return JSONResponse(
            status_code=exc.status_code,
            content=body,
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_exception_envelope(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        from fastapi.encoders import jsonable_encoder

        return JSONResponse(
            status_code=422,
            content={
                "detail": jsonable_encoder(exc.errors()),
                "code": "validation_error",
            },
        )

    @app.exception_handler(Exception)
    async def _unhandled_exception_envelope(
        _request: Request, exc: Exception
    ) -> JSONResponse:
        logger.exception("Unhandled gateway exception: %s", type(exc).__name__)
        return JSONResponse(
            status_code=500,
            content={
                "detail": "internal server error",
                "code": "internal_error",
            },
        )

    auth_config = resolve_auth_config(bind_host=bind_host, auth_token=auth_token)
    app.add_middleware(GatewayAuthMiddleware, auth_config=auth_config)
    app.state.instance_id = instance_id or str(uuid.uuid4())
    app.state.auth_config = auth_config
    app.state.shutdown_callback = None
    app.state.execution_registry = RunExecutionRegistry()
    app.state.runtime_mutation_lock = asyncio.Lock()

    # PG DSN 配置时构造期先用轻量内存占位，待 lifespan 统一建/收 PGSessionStore，
    # 避免 PG 模式下在构造期提前打开多余 SQLite 文件句柄；未配 PG 时默认本地 SQLite。
    from engram.backend.app.gateway.session_store import (
        InMemorySessionStore,
        build_default_session_store,
    )

    initial_store = (
        InMemorySessionStore()
        if pg_dsn_from_env()
        else build_default_session_store()
    )
    app.state.session_registry = SessionRegistry(store=initial_store)
    from engram.backend.app.gateway.config_api import mount_config_routes
    from engram.backend.app.gateway.mcp_api import mount_mcp_routes
    from engram.backend.app.gateway.skill_api import mount_skill_routes

    mount_config_routes(app)
    mount_memory_routes(app)
    mount_status_routes(app)
    mount_execution_routes(app)
    mount_mcp_routes(app)
    mount_skill_routes(app)
    app.state.runtime = None  # lifespan 填充；会话 CRUD 不依赖它
    app.state.run_store = None  # lifespan 填充（PG 或本地 SQLite）

    @app.get("/health")
    def health() -> dict:
        """公开非敏感探活端点：返回实例标识与就绪状态（绝不含密钥或 DSN）。"""
        return {
            "status": "ok",
            "service": "engram-gateway",
            "instance_id": app.state.instance_id,
            "ready": app.state.runtime is not None,
        }

    @app.post("/sessions", response_model=SessionResponse, status_code=201)
    def create_session(request: SessionCreateRequest | None = None) -> SessionResponse:
        """新建/注册会话——唯一的轻管理写入端点（fix-tui-smoke-issues：
        TUI 会话注册）。分配独立 thread_id（会话间状态互不污染的作用域键）；
        请求携带 thread_id 时两侧用同一线程键（幂等：已注册返回既有记录）。
        无请求体可用（全默认值：default-user、网关生成 thread_id、无元数据）。"""
        request = request or SessionCreateRequest()
        record = app.state.session_registry.create(
            user_id=request.user_id,
            metadata=request.metadata,
            thread_id=request.thread_id,
        )
        return _to_response(record)

    @app.get("/sessions", response_model=list[SessionResponse])
    def list_sessions(user_id: str | None = None) -> list[SessionResponse]:
        """会话列表；?user_id= 过滤。"""
        return [
            _to_response(r)
            for r in app.state.session_registry.list(user_id=user_id)
        ]

    @app.get("/sessions/{session_id}", response_model=SessionResponse)
    def get_session(session_id: str) -> SessionResponse:
        record = app.state.session_registry.get(session_id)
        if record is None:
            raise HTTPException(status_code=404, detail="session not found")
        return _to_response(record)

    @app.patch("/sessions/{session_id}", response_model=SessionResponse)
    def rename_session(session_id: str, payload: RenameRequest) -> SessionResponse:
        """重命名会话（metadata.title）。空 title 400；未知 id 404。"""
        title = (payload.title or "").strip()
        if not title:
            raise HTTPException(status_code=400, detail="title must be non-empty")
        updated = app.state.session_registry.rename(session_id, title)
        if updated is None:
            raise HTTPException(status_code=404, detail="session not found")
        return _to_response(updated)

    @app.delete("/sessions/{session_id}", status_code=204)
    def delete_session(session_id: str) -> None:
        record = app.state.session_registry.get(session_id)
        if record is None:
            raise HTTPException(status_code=404, detail="session not found")
        deleted = app.state.session_registry.delete(session_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="session not found")
        _cleanup_session_thread_artifacts(app, record.thread_id)

    return app


def _cleanup_session_thread_artifacts(app: FastAPI, thread_id: str | None) -> None:
    """Best-effort cleanup of local thread directories and checkpointer thread history."""
    cleaned_thread_id = (thread_id or "").strip()
    if not cleaned_thread_id:
        return

    runtime = getattr(app.state, "runtime", None)
    logs_root = getattr(runtime, "logs_root", None) if runtime is not None else None
    if not logs_root and runtime is not None:
        cfg = getattr(runtime, "config", None)
        rc = getattr(cfg, "runtime", None) if cfg is not None else None
        logs_root = getattr(rc, "logs_root", None) if rc is not None else None

    candidate_roots: list[_Path] = []
    if logs_root:
        candidate_roots.append((_Path(str(logs_root)) / "threads").resolve())
    candidate_roots.append((_Path(".engram") / "logs" / "threads").resolve())
    candidate_roots.append((_Path(".engram") / "threads").resolve())

    deduped_roots: list[_Path] = []
    seen_roots: set[_Path] = set()
    for root in candidate_roots:
        if root not in seen_roots:
            seen_roots.add(root)
            deduped_roots.append(root)

    for root in deduped_roots:
        try:
            thread_dir = (root / cleaned_thread_id).resolve()
            if (
                thread_dir != root
                and thread_dir.is_relative_to(root)
                and thread_dir.exists()
                and thread_dir.is_dir()
            ):
                shutil.rmtree(thread_dir)
        except Exception:
            logger.warning(
                "Failed to remove thread directory for thread_id=%s under %s",
                cleaned_thread_id,
                root,
                exc_info=True,
            )

    checkpointer = getattr(runtime, "checkpointer", None) if runtime is not None else None
    if checkpointer is None and runtime is not None:
        leader = getattr(runtime, "leader_agent", None)
        graph = getattr(leader, "graph", None)
        checkpointer = getattr(graph, "checkpointer", None)
    if checkpointer is None:
        from engram.backend.agents.runtime import checkpointer as _cp_mod

        checkpointer = getattr(_cp_mod, "_cp", None)

    delete_thread = getattr(checkpointer, "delete_thread", None) if checkpointer is not None else None
    if callable(delete_thread):
        try:
            delete_thread(cleaned_thread_id)
        except Exception:
            logger.warning(
                "Failed to delete checkpointer history for thread_id=%s",
                cleaned_thread_id,
                exc_info=True,
            )


class RenameRequest(BaseModel):
    """PATCH /sessions/{id} 请求体。"""
    title: str = ""


def _to_response(record) -> SessionResponse:
    return SessionResponse(
        session_id=record.session_id,
        thread_id=record.thread_id,
        user_id=record.user_id,
        created_at=record.created_at,
        status=record.status,
        metadata=record.metadata,
    )


# 模块级实例：uvicorn engram.backend.app.gateway.main:app 直接可用。
app = create_app()
