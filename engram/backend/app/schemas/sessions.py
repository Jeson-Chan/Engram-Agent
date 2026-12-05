"""会话相关 API schema（gateway /sessions 端点）。"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, Field, field_validator

_SAFE_THREAD_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class SessionCreateRequest(BaseModel):
    """POST /sessions 请求体（轻管理写入：TUI 会话注册）。

    三字段均可选：不传即默认用户、网关生成 thread_id、无元数据；
    TUI 注册时带 thread_id（两侧同一线程键）与标题元数据。
    """

    user_id: str = "default-user"
    thread_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("thread_id")
    @classmethod
    def _validate_thread_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned or ".." in cleaned or not _SAFE_THREAD_ID_RE.fullmatch(cleaned):
            raise ValueError("thread_id must match ^[A-Za-z0-9._-]+$ and not contain '..'")
        return cleaned


class SessionResponse(BaseModel):
    """会话资源表示（创建/详情/列表共用）。"""

    session_id: str
    thread_id: str
    user_id: str
    created_at: str
    status: str
    metadata: dict[str, Any] = Field(default_factory=dict)
