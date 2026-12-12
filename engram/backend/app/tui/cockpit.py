"""TUI 研究驾驶舱面板 — tui-research-cockpit（任务 6.1/6.2/6.3）。

Web 与 TUI 共用同一套网关只读 API（gateway-client-api）：
- Ctrl+K 会话切换器（列表 + 新建）
- Ctrl+R Run 时间线（运行历史 + 持久事件日志）
- Ctrl+M Memory 面板（统计 + 过滤列表）
- Ctrl+J Inspector（模型/模式/能力 + Context 预算）

GatewayClient：同步 HTTP（urllib，零新依赖）；`ENGRAM_GATEWAY_URL`
（默认 http://127.0.0.1:8000）。网关不在线 → 各面板显式"离线"空态，
TUI 本体的对话/研究流（进程内 runtime）不受影响——Web 故障不影响
终端入口的红线在 TUI 侧同样成立。

所有弹层 Escape 带 priority=True（缺陷 H：焦点在输入控件时也能关）。
"""

from __future__ import annotations

import inspect
import os
import threading
from pathlib import Path
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual import events
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, ListItem, ListView, LoadingIndicator, Select, Static

from engram.backend.app.client.gateway_client import (
    GatewayAuthError,
    GatewayClient as _CoreGatewayClient,
    GatewayClientError,
    GatewayConnectionError,
    GatewayRunError,
    GatewayTimeoutError,
)
from engram.backend.app.i18n import t
from engram.backend.app.tui import theme


def capability_lines(report: Any) -> list[Text]:
    """能力矩阵 → Text 行。与 CLI `engram doctor` 消费同一份 DoctorReport。"""
    marks = {
        "on": ("●", theme.ACCENT_SUCCESS),
        "off": ("○", theme.TEXT_DIM),
        "broken": ("✕", theme.ACCENT_ERROR),
    }
    lines = [Text(t("cockpit.caps.heading"), style=f"bold {theme.TEXT_PRIMARY}")]
    deployment = getattr(report, "deployment", None)
    if deployment:
        env_label = t("cockpit.caps.docker") if deployment == "docker" else t("cockpit.caps.host")
        lines.append(Text(t("cockpit.caps.env", env=env_label), style=theme.ACCENT_BRAND))
    for cap in report.capabilities:
        symbol, style = marks.get(cap.state, ("?", theme.TEXT_DIM))
        row = Text(f"{symbol} {cap.label}: {cap.state}", style=style)
        if cap.state != "on":
            row.append(f" — {cap.detail}", style=theme.TEXT_DIM)
        lines.append(row)
    return lines


_OFFLINE = "网关离线（ENGRAM_GATEWAY_URL）——面板数据不可用，请确认网关已启动后重试"


def _call_capabilities_on(client: Any, *, refresh: bool = False) -> Any:
    """调用 capabilities(refresh=...)，若注入 stub 未声明 refresh 参数则回退无参调用。"""
    fn = client.capabilities
    try:
        params = inspect.signature(fn).parameters
        accepts_refresh = "refresh" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except (TypeError, ValueError):
        accepts_refresh = False
    if accepts_refresh:
        return fn(refresh=refresh)
    return fn()


class GatewayClient:
    """驾驶舱容错适配器：统一委托 `engram/backend/app/client/gateway_client.GatewayClient`。

    保持面板层容错语义（网络离线或超时返回 None / False，由面板展示离线态而不崩溃）；
    内部按线程隔离最近错误态并复用底层 httpx 连接池。
    """

    def __init__(
        self,
        base_url: str | None = None,
        *,
        token: str | None = None,
        runtime_dir: Path | None = None,
        timeout: float = 5.0,
        core_client: _CoreGatewayClient | None = None,
    ) -> None:
        self.base = (
            base_url
            or os.environ.get("ENGRAM_GATEWAY_URL", "http://127.0.0.1:8000").rstrip("/")
        ).rstrip("/")
        self.timeout = timeout
        self._explicit_token = token
        self._runtime_dir = runtime_dir
        self._injected_core = core_client
        self._client_lock = threading.Lock()
        self._core_clients: dict[float, _CoreGatewayClient] = {}
        self._core_tokens: dict[float, str | None] = {}
        self._err_lock = threading.Lock()
        self._err_local = threading.local()
        self._latest_error: str | None = None
        self._latest_error_kind: str | None = None

    @property
    def last_error(self) -> str | None:
        if getattr(self._err_local, "_initialized", False):
            return getattr(self._err_local, "last_error", None)
        with self._err_lock:
            return self._latest_error

    @last_error.setter
    def last_error(self, value: str | None) -> None:
        self._err_local._initialized = True
        self._err_local.last_error = value
        with self._err_lock:
            self._latest_error = value

    @property
    def last_error_kind(self) -> str | None:
        if getattr(self._err_local, "_initialized", False):
            return getattr(self._err_local, "last_error_kind", None)
        with self._err_lock:
            return self._latest_error_kind

    @last_error_kind.setter
    def last_error_kind(self, value: str | None) -> None:
        self._err_local._initialized = True
        self._err_local.last_error_kind = value
        with self._err_lock:
            self._latest_error_kind = value

    def _resolve_token(self) -> str | None:
        if self._explicit_token is not None:
            return self._explicit_token
        from engram.backend.app.client.gateway_supervisor import (
            resolve_gateway_token,
        )

        return resolve_gateway_token(self.base, runtime_dir=self._runtime_dir)

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        token = self._resolve_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if extra:
            headers.update(extra)
        return headers

    def _get_core(self, timeout: float | None = None) -> _CoreGatewayClient:
        if self._injected_core is not None:
            return self._injected_core
        eff_timeout = float(self.timeout if timeout is None else timeout)
        token = self._resolve_token()
        with self._client_lock:
            existing = self._core_clients.get(eff_timeout)
            if existing is not None and self._core_tokens.get(eff_timeout) == token:
                return existing
            if existing is not None:
                try:
                    existing.close()
                except Exception:
                    pass
            cli = _CoreGatewayClient(
                self.base,
                token=token,
                timeout=eff_timeout,
            )
            self._core_clients[eff_timeout] = cli
            self._core_tokens[eff_timeout] = token
            return cli

    def _client(self) -> _CoreGatewayClient:
        return self._get_core()

    def close(self) -> None:
        """关闭所有缓存的底层 HTTP 客户端连接池。"""
        with self._client_lock:
            clients = list(self._core_clients.values())
            self._core_clients.clear()
            self._core_tokens.clear()
        for cli in clients:
            try:
                cli.close()
            except Exception:
                pass

    def _record_error(self, exc: Exception) -> None:
        msg = str(exc)
        msg_lower = msg.lower()
        if (
            isinstance(exc, GatewayAuthError)
            or "HTTP 401" in msg
            or "HTTP 403" in msg
            or "authentication failed" in msg_lower
        ):
            kind = "auth"
        elif (
            isinstance(exc, GatewayTimeoutError)
            or "timed out" in msg_lower
            or "timeout" in msg_lower
        ):
            kind = "timeout"
        elif "HTTP 503" in msg:
            kind = "service_unavailable"
        elif isinstance(exc, GatewayRunError) or "HTTP " in msg:
            kind = "error"
        elif (
            isinstance(exc, (GatewayConnectionError, OSError, ValueError))
            or "connection refused" in msg_lower
            or ("failed:" in msg_lower and "HTTP " not in msg)
        ):
            kind = "offline"
        else:
            kind = "error"
        self._err_local._initialized = True
        self._err_local.last_error = msg
        self._err_local.last_error_kind = kind
        with self._err_lock:
            self._latest_error = msg
            self._latest_error_kind = kind

    def error_hint(self, fallback: str | None = None) -> str:
        """根据当前线程最近一次错误类型返回面向用户的诊断文案。"""
        kind = self.last_error_kind
        err = self.last_error
        if kind == "auth":
            return t("err.auth", err=err)
        if kind == "timeout":
            return t("err.timeout", err=err)
        if kind == "service_unavailable":
            return t("err.503", err=err)
        if kind == "error":
            return t("err.error", err=err)
        if fallback is None or fallback == _OFFLINE:
            return t("err.offline")
        return fallback

    def _call(self, fn: Any, default: Any = None, *, timeout: float | None = None) -> Any:
        self._err_local._initialized = True
        self._err_local.last_error = None
        self._err_local.last_error_kind = None
        cli = self._get_core(timeout=timeout)
        try:
            return fn(cli)
        except (GatewayClientError, OSError, ValueError) as exc:
            self._record_error(exc)
            return default

    def capabilities(self, refresh: bool = False) -> dict | None:
        return self._call(
            lambda c: _call_capabilities_on(c, refresh=refresh),
            None,
            timeout=max(float(self.timeout), 12.0),
        )

    def sessions(self, user_id: str | None = None) -> list[dict] | None:
        return self._call(lambda c: c.list_sessions(user_id=user_id), None)

    def create_session(
        self,
        thread_id: str | None = None,
        title: str = "会话 1",
        user_id: str = "default-user",
    ) -> dict | None:
        return self._call(
            lambda c: c.create_session(
                user_id=user_id,
                thread_id=thread_id,
                metadata={"title": title},
            ),
            None,
        )

    def get_messages(self, session_id: str) -> list[dict] | None:
        return self._call(lambda c: c.get_messages(session_id), None)

    def runs(self, session_id: str) -> list[dict] | None:
        return self._call(lambda c: c.get_runs(session_id), None)

    def run_events(self, run_id: str) -> dict | None:
        return self._call(lambda c: c.run_events(run_id, limit=300), None)

    def memory_stats(self, user_id: str | None = None) -> dict | None:
        return self._call(lambda c: c.memory_stats(user_id=user_id), None)

    def memory_traces(
        self,
        user_id: str | None = None,
        q: str | None = None,
        *,
        type: str | None = None,
        status: str | None = None,
        layer: str | None = None,
    ) -> list[dict] | None:
        def _invoke(c: Any) -> Any:
            fn = c.memory_traces
            try:
                params = inspect.signature(fn).parameters
                accepts_filters = "type" in params or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                )
            except (TypeError, ValueError):
                accepts_filters = False
            if accepts_filters:
                return fn(user_id=user_id, q=q, type=type, status=status, layer=layer, limit=50)
            return fn(user_id=user_id, q=q, limit=50)

        return self._call(_invoke, None)

    def recall_memory(
        self,
        q: str,
        user_id: str | None = None,
        top_k: int = 5,
    ) -> dict | None:
        return self._call(lambda c: c.recall_memory(q=q, user_id=user_id, top_k=top_k), None)

    def status(self) -> dict | None:
        return self._call(lambda c: c.status(), None)

    def install_pi_cli(self) -> dict[str, Any]:
        return self._get_core(timeout=max(float(self.timeout), 310.0)).install_pi_cli()

    def get_config(self) -> dict[str, Any] | None:
        return self._call(lambda c: c.get_config(), None)

    def update_config(self, updates: dict[str, str]) -> dict[str, Any]:
        return self._get_core(timeout=max(float(self.timeout), 30.0)).update_config(updates)

    def delete_session(self, session_id: str) -> bool:
        return bool(self._call(lambda c: c.delete_session(session_id), False))

    def patch_session(self, session_id: str, title: str) -> dict | None:
        return self._call(lambda c: c.patch_session(session_id, title=title), None)

    def memory_delete(
        self,
        trace_id: str | None = None,
        user_id: str | None = None,
        preview: bool = False,
    ) -> dict | None:
        return self._call(
            lambda c: c.memory_delete(trace_id=trace_id, user_id=user_id, preview=preview),
            None,
        )

    def create_memory_trace(
        self,
        content: str,
        memory_type: str = "episodic",
        importance: float = 0.7,
        user_id: str = "default-user",
        thread_id: str | None = None,
    ) -> dict | None:
        return self._call(
            lambda c: c.create_memory_trace(
                content=content,
                type=memory_type,
                importance=importance,
                user_id=user_id,
                thread_id=thread_id,
            ),
            None,
        )

    def consolidate_memory(
        self,
        session_id: str | None = None,
        user_id: str = "default-user",
        force: bool = True,
    ) -> dict | None:
        return self._call(
            lambda c: c.consolidate_memory(
                session_id=session_id,
                user_id=user_id,
                force=force,
            ),
            None,
            timeout=max(float(self.timeout), 60.0),
        )

    def save_memory_turns(
        self,
        session_id: str,
        *,
        turns: int = 1,
        user_id: str = "default-user",
    ) -> dict[str, Any] | None:
        return self._call(
            lambda c: c.save_memory_turns(
                session_id,
                turns=turns,
                user_id=user_id,
            ),
            None,
            timeout=max(float(self.timeout), 60.0),
        )

    def list_mcp_servers(self) -> dict | None:
        return self._call(lambda c: c.list_mcp_servers(), None)

    def add_mcp_server(self, payload: dict[str, Any]) -> dict[str, Any]:
        """添加 MCP Server（异常向上透传以便面板展示脱敏后的具体错误）。"""
        return self._get_core(timeout=max(float(self.timeout), 60.0)).add_mcp_server(payload)

    def remove_mcp_server(self, name: str) -> dict[str, Any]:
        return self._get_core(timeout=max(float(self.timeout), 30.0)).remove_mcp_server(name)

    def reload_mcp(self) -> dict[str, Any]:
        return self._get_core(timeout=max(float(self.timeout), 60.0)).reload_mcp()

    def list_skills(self, q: str | None = None) -> dict | None:
        return self._call(lambda c: c.list_skills(q=q), None)

    def list_skills_info(self) -> dict | None:
        return self._call(lambda c: c.list_skills_info(), None)

    def get_skill_info(self, name: str) -> dict[str, Any]:
        return self._get_core().get_skill_info(name)

    def evolve_skills(
        self,
        *,
        mode: str = "cycle",
        skill_name: str | None = None,
        pattern: str | None = None,
    ) -> dict[str, Any]:
        return self._get_core(timeout=max(float(self.timeout), 120.0)).evolve_skills(
            mode=mode, skill_name=skill_name, pattern=pattern
        )

    def steer(self, session_id: str, message: str) -> dict[str, Any]:
        return self._get_core().steer(session_id, message=message)

    def generate_report(
        self, session_id: str, topic: str | None = None
    ) -> dict[str, Any]:
        return self._get_core(timeout=max(float(self.timeout), 120.0)).generate_report(
            session_id, topic=topic
        )


class CockpitPanel(ModalScreen):
    """驾驶舱弹层基类：Escape priority（缺陷 H）+ 统一 Brutalist 容器。"""

    BINDINGS = [Binding("escape", "dismiss_panel", "Close", show=False, priority=True)]

    DEFAULT_CSS = f"""
    CockpitPanel {{ align: center middle; background: {theme.BG} 65%; }}
    CockpitPanel > #panel-box {{
        width: 80%; height: 80%; background: {theme.SURFACE};
        border: heavy {theme.BORDER}; padding: 1 2;
    }}
    """

    def compose(self) -> ComposeResult:
        with Vertical(id="panel-box"):
            with VerticalScroll():
                yield from self.panel_content()

    def panel_content(self) -> ComposeResult:  # pragma: no cover - abstract
        yield Static("")

    def action_dismiss_panel(self) -> None:
        self.dismiss(None)


class RenamePrompt(ModalScreen):
    """会话重命名输入弹层（surface-parity）。

    打开即聚焦预填当前标题；Enter 提交（空标题拒绝并提示）、Esc 取消。
    dismiss(title: str) 提交；dismiss(None) 取消。
    """

    BINDINGS = [Binding("escape", "cancel", "Cancel", show=False, priority=True)]

    DEFAULT_CSS = f"""
    RenamePrompt {{ align: center middle; background: {theme.BG} 65%; }}
    RenamePrompt > #rename-box {{
        width: 60%; height: auto; background: {theme.SURFACE};
        border: heavy {theme.BORDER_FOCUS}; padding: 1 2;
    }}
    """

    def __init__(self, current: str) -> None:
        super().__init__()
        self._current = current

    def compose(self) -> ComposeResult:
        with Vertical(id="rename-box"):
            yield Static(t("cockpit.sessions.rename_title"), id="rename-title")
            yield Input(value=self._current, id="rename-input")

    def on_mount(self) -> None:
        try:
            self.query_one("#rename-input", Input).focus()
        except Exception:
            pass

    def on_input_submitted(self, event: Input.Submitted) -> None:
        title = event.value.strip()
        if not title:
            try:
                self.query_one("#rename-title", Static).update(
                    Text(t("cockpit.sessions.rename_empty"), style="red"),
                )
            except Exception:
                pass
            return
        self.dismiss(title)

    def action_cancel(self) -> None:
        self.dismiss(None)


class SessionSwitcher(ModalScreen):
    """会话切换器（Ctrl+K）：网关会话列表 + 新建 + 删除（↑↓ Enter / d）。"""

    BINDINGS = [Binding("escape", "dismiss_panel", "Close", show=False, priority=True)]

    DEFAULT_CSS = f"""
    SessionSwitcher {{ align: center middle; background: {theme.BG} 65%; }}
    SessionSwitcher > #panel-box {{
        width: 80%; height: 70%; background: {theme.SURFACE};
        border: heavy {theme.BORDER}; padding: 1 2;
    }}
    """

    def __init__(
        self, gateway: GatewayClient, user_id: str,
        active_session_id: str | None = None,
        fallback_threads: list[str] | None = None,
    ) -> None:
        super().__init__()
        self._gateway = gateway
        self._user_id = user_id
        self._active_session_id = active_session_id  # 删活跃会话时回落新建
        self._fallback_threads = list(fallback_threads or [])  # 网关离线时的回退列表
        self._sessions: list[dict] = []
        self._pending_delete: int | None = None  # 行内确认态：待删列表索引
        self.offline_text = ""  # worker 完成前测试可读（空态）

    def compose(self) -> ComposeResult:
        with Vertical(id="panel-box"):
            yield Static(
                t("cockpit.sessions.title_bar"),
                id="switcher-title",
            )
            # 加载态（fix-skill-command-and-panel-polish）：动画 + 文案，
            # _render_data 三路（成功/离线/回退）都会清除本区。
            with Vertical(id="switcher-loading"):
                yield LoadingIndicator(id="switcher-progress")
                yield Static(t("cockpit.common.loading"), id="switcher-loading-text")
            yield Static("", id="switcher-status")
            yield ListView(id="switcher-list")

    def on_mount(self) -> None:
        # review medium：阻塞 HTTP 不在事件循环里做——thread worker 拉数
        # 据后 call_from_thread 更新 UI（列表项构建放 _render）
        self.run_worker(self._fetch_sessions, thread=True, exclusive=True)

    def _fetch_sessions(self) -> None:
        sessions = self._gateway.sessions(self._user_id)
        hint = t("err.offline")
        if sessions is None:
            if hasattr(self._gateway, "error_hint"):
                hint = self._gateway.error_hint(hint)
            if self._fallback_threads:
                # 网关离线回退（fix-tui-smoke-issues）：checkpointer thread 列表
                # （标题降级为 id 尾段——thread-* 前缀无区分度）；形态对齐网关
                # 记录供同一渲染/选择路径。
                sessions = [
                    {
                        "session_id": tid,
                        "thread_id": tid,
                        "user_id": self._user_id,
                        "metadata": {"title": f"{t('cockpit.sessions.local_prefix')}…{tid[-12:]}"},
                    }
                    for tid in self._fallback_threads
                ]
        # call_from_thread 是 App 的方法（Screen 没有）——经 self.app 转发
        try:
            self.app.call_from_thread(self._render_data, sessions, error_hint=hint)
        except Exception:
            pass

    def _label_for(self, s: dict) -> str:
        prefix = (
            "● "
            if self._active_session_id and s.get("session_id") == self._active_session_id
            else ""
        )
        return (
            f"{prefix}{str((s.get('metadata') or {}).get('title') or s['session_id'][:8])}"
            f"  ·  {s.get('user_id', '')}  ·  {s['session_id'][:12]}"
        )

    def _clear_loading(self) -> None:
        """三路（成功/离线/回退）共用：隐藏加载动画区。"""
        try:
            self.query_one("#switcher-loading", Vertical).display = False
        except Exception:
            pass

    def _render_data(
        self,
        sessions: list[dict] | None,
        *,
        error_hint: str | None = None,
    ) -> None:
        self._clear_loading()
        status = self.query_one("#switcher-status", Static)
        if sessions is None:
            hint = error_hint or (
                self._gateway.error_hint(t("err.offline"))
                if hasattr(self._gateway, "error_hint")
                else t("err.offline")
            )
            self.offline_text = hint + "\n" + t("cockpit.sessions.offline_new")
            status.update(Text(self.offline_text, style="dim"))
            sessions = []
        else:
            status.update(Text(""))
        # 只保留实际渲染的截断列表（review medium：>30 会话时"新建"项
        # 索引会落在旧列表范围内，选择"新建"会误切到未展示的会话）
        self._sessions = sessions[:30]
        if not self._sessions and not self.offline_text:
            # 空态（fix-skill-command-and-panel-polish）：无任何会话时明确提示，
            # 不留"加载中"或空列表假象；放 status 行（列表项会被误选中）。
            # 离线路径（offline_text 非空）保留离线文案，不覆盖。
            status.update(Text(t("cockpit.sessions.empty_hint"), style="dim"))
        items = [
            ListItem(Label(self._label_for(s)))
            for s in self._sessions
        ]
        items.append(ListItem(Label(t("cockpit.sessions.new_item"))))
        self.query_one("#switcher-list", ListView).extend(items)
        try:
            lv = self.query_one("#switcher-list", ListView)
            if lv.index is None:
                lv.index = 0  # 聚焦不自动高亮——d/r 需要 index
            lv.focus()
        except Exception:
            pass

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        # 确认态下 Enter 不触发切换（只认 y/N；Enter 视作取消，见 on_key）
        if self._pending_delete is not None:
            event.stop()
            return
        index = event.list_view.index if event.list_view.index is not None else -1
        if index is None or index < 0:
            return
        if index >= len(self._sessions):
            self.dismiss("__new__")
        else:
            # dismiss 完整记录（session_id/thread_id/title 一次带回——
            # 调用方不再二次 HTTP 拉列表，review medium）
            self.dismiss(self._sessions[index])

    async def on_key(self, event: events.Key) -> None:
        """d 发起删除 / r 重命名；确认态 y 确认、其余任意键取消（Enter 也取消）。"""
        if event.key == "escape":
            return  # 走 BINDINGS 的 dismiss_panel
        if self._pending_delete is None:
            if event.key == "d":
                index = self._list_index()
                if index is not None and 0 <= index < len(self._sessions):
                    self._pending_delete = index
                    self._set_item_label(index, t("cockpit.sessions.confirm_delete"))
                    self._note(Text(t("cockpit.sessions.delete_warn"), style="yellow"))
                event.stop()  # 不落入 ListView 的键处理
            elif event.key == "r":
                # surface-parity：行内重命名（弹入输入层，Enter PATCH 提交）
                index = self._list_index()
                if index is not None and 0 <= index < len(self._sessions):
                    record = self._sessions[index]
                    current = str((record.get("metadata") or {}).get("title") or "")
                    self.app.push_screen(
                        RenamePrompt(current),
                        lambda title: self._apply_rename(record, title),
                    )
                event.stop()
            return
        # 确认态
        if event.key == "y":
            index = self._pending_delete
            self._pending_delete = None
            self._confirm_delete(index)
        else:
            self._cancel_delete()
        event.stop()

    def _list_index(self) -> int | None:
        try:
            lv = self.query_one("#switcher-list", ListView)
            return lv.index
        except Exception:
            return None

    def _set_item_label(self, index: int, text: str) -> None:
        try:
            item = self.query_one("#switcher-list", ListView).children[index]
            label = item.query_one(Label)
            label.update(text)
        except Exception:
            pass

    def _note(self, text: Text) -> None:
        try:
            self.query_one("#switcher-status", Static).update(text)
        except Exception:
            pass

    def _confirm_delete(self, index: int) -> None:
        if index >= len(self._sessions):
            self._cancel_delete()
            return
        record = self._sessions[index]
        session_id = record["session_id"]

        def _done(deleted: bool) -> None:
            if deleted:
                self._sessions.pop(index)
                self._remove_item(index)
                self._note(Text(t("cockpit.sessions.deleted", sid=session_id[:12]), style="green"))
                # 删除的是当前活跃会话 → 退出到欢迎态（不自动新建空会话）
                if session_id == self._active_session_id:
                    self.dismiss("__deleted_active__")
                    return
                if not self._sessions:
                    self._note(Text(t("cockpit.sessions.all_deleted"), style="dim"))
            else:
                # 失败：恢复行文案，提示重试；列表不变
                self._restore_item_label(index)
                self._note(Text(t("cockpit.sessions.delete_failed"), style="red"))

        # 阻塞 HTTP 挪 thread worker（review medium 同款模式）
        def _run() -> None:
            deleted = self._gateway.delete_session(session_id)
            self.app.call_from_thread(_done, deleted)

        self.run_worker(_run, thread=True, exclusive=True)

    def _cancel_delete(self) -> None:
        if self._pending_delete is not None:
            self._restore_item_label(self._pending_delete)
            self._pending_delete = None
            self._note(Text(t("cockpit.common.cancelled"), style="dim"))

    def _apply_rename(self, record: dict, title: str | None) -> None:
        """surface-parity：重命名结果回调（title None = 取消）。"""
        if title is None:
            return
        session_id = record["session_id"]

        def _done(updated: dict | None) -> None:
            if not updated:
                self._note(Text(t("cockpit.sessions.rename_failed"), style="red"))
                return
            record.setdefault("metadata", {})["title"] = title
            for i, s in enumerate(self._sessions):
                if s.get("session_id") == session_id:
                    self._set_item_label(i, self._label_for(s))
                    break
            self._note(Text(t("cockpit.sessions.renamed", title=title), style="green"))

        def _run() -> None:
            updated = self._gateway.patch_session(session_id, title)
            self.app.call_from_thread(_done, updated)

        self.run_worker(_run, thread=True, exclusive=True)

    def _remove_item(self, index: int) -> None:
        try:
            lv = self.query_one("#switcher-list", ListView)
            # children 与会话列表一一对应（会话行 + 新建行）；DOM 节点用 remove()
            if 0 <= index < len(lv.children):
                lv.children[index].remove()
            # 保持高亮在合法范围
            if lv.index is not None and lv.index >= len(lv.children):
                lv.index = max(0, len(lv.children) - 1)
        except Exception:
            pass

    def _restore_item_label(self, index: int) -> None:
        if index < len(self._sessions):
            self._set_item_label(index, self._label_for(self._sessions[index]))

    def action_dismiss_panel(self) -> None:
        self.dismiss(None)


class RunTimelinePanel(CockpitPanel):
    """Run 时间线（Ctrl+R）：会话运行历史 + 持久事件日志。"""

    def __init__(
        self, gateway: GatewayClient, session_id: str | None,
        thread_id: str | None = None,
    ) -> None:
        super().__init__()
        self._gateway = gateway
        self._session_id = session_id
        # 注意：不能用 _thread_id——Textual MessagePump 内部同名属性会在
        # 挂载后被覆盖为原生线程 id（fix-tui-smoke-issues 实测踩坑）
        self._reconcile_thread_id = thread_id  # 无 session_id 时按 thread 对账（自愈）
        self.rendered_text = ""  # worker 完成前测试可读（空态）

    def panel_content(self) -> ComposeResult:
        yield Static(t("cockpit.runs.title"), id="timeline-title")
        yield Static(t("cockpit.common.loading"), id="timeline-content")

    def on_mount(self) -> None:
        # review medium：阻塞 HTTP 挪 thread worker
        self.run_worker(self._fetch_timeline, thread=True, exclusive=True)

    def _fetch_timeline(self) -> None:
        session_id = self._session_id
        reconcile_failed = False
        hint = t("err.offline")
        if not session_id and self._reconcile_thread_id:
            # 无已注册 session（旧会话/注册时网关离线）→ 按 thread_id 反查
            # 注册表对账（fix-tui-smoke-issues 补录）：命中即自愈，不误报离线
            sessions = self._gateway.sessions()
            if sessions is None:
                reconcile_failed = True
                if hasattr(self._gateway, "error_hint"):
                    hint = self._gateway.error_hint(hint)
            else:
                for record in sessions:
                    if record.get("thread_id") == self._reconcile_thread_id:
                        session_id = record.get("session_id")
                        break
        runs = self._gateway.runs(session_id) if session_id else None
        if runs is None and session_id and hasattr(self._gateway, "error_hint"):
            hint = self._gateway.error_hint(hint)
        events = self._gateway.run_events(runs[0]["run_id"]) if runs else None
        try:
            self.app.call_from_thread(
                self._render_data, runs, events, session_id, reconcile_failed, error_hint=hint,
            )
        except Exception:
            pass

    def _render_data(
        self,
        runs: list[dict] | None,
        events: dict | None,
        session_id: str | None = None,
        reconcile_failed: bool = False,
        *,
        error_hint: str | None = None,
    ) -> None:
        lines = [Text(t("cockpit.runs.history_heading"), style="bold")]
        if runs is None:
            if session_id or reconcile_failed:
                hint = error_hint or (
                    self._gateway.error_hint(t("err.offline"))
                    if hasattr(self._gateway, "error_hint")
                    else t("err.offline")
                )
                lines.append(Text(hint, style="dim"))
            elif self._reconcile_thread_id:
                lines.append(Text(t("cockpit.runs.unregistered"), style="dim"))
            else:
                lines.append(Text(t("cockpit.runs.new_session"), style="dim"))
        elif not runs:
            lines.append(Text(t("cockpit.runs.empty"), style="dim"))
        else:
            for r in runs[:10]:
                status = r.get("status", "?")
                style = {"success": "green", "error": "red", "running": "yellow"}.get(status, "white")
                lines.append(Text(f"● {r['run_id'][:18]}  {status}", style=style))
            latest = runs[0]
            if events:
                lines.append(Text(
                    t("cockpit.runs.recent_events", run_id=latest["run_id"][:18]),
                    style="bold",
                ))
                for e in events.get("events", [])[:40]:
                    lines.append(
                        Text(f"  · {e.get('event_type', '')}  {(e.get('created_at') or '')[11:19]}", style="dim"),
                    )
        self.rendered_text = "\n".join(str(t) for t in lines)
        self.query_one("#timeline-content", Static).update(Text("\n").join(lines))


class AddMemoryPrompt(ModalScreen[tuple[str, str] | None]):
    """手动添加记忆输入弹层（a 键触发）。

    输入记忆正文并选择记忆类型（episodic / semantic / procedural），
    Enter 或点击添加按钮返回 (content, memory_type)，Esc 返回 None。
    """

    BINDINGS = [Binding("escape", "cancel", "Cancel", show=False, priority=True)]

    DEFAULT_CSS = f"""
    AddMemoryPrompt {{ align: center middle; background: {theme.BG} 65%; }}
    AddMemoryPrompt > #add-memory-box {{
        width: 68; max-width: 90%; height: auto; background: {theme.SURFACE};
        border: heavy {theme.BORDER_FOCUS}; padding: 1 2;
    }}
    AddMemoryPrompt #add-memory-input {{ height: 3; margin: 1 0; }}
    AddMemoryPrompt #add-memory-type {{ height: 3; margin-bottom: 1; }}
    AddMemoryPrompt #add-memory-actions {{ height: 3; align-horizontal: right; }}
    """

    def compose(self) -> ComposeResult:
        with Vertical(id="add-memory-box"):
            yield Static(t("cockpit.memory.add_title"), id="add-memory-title")
            yield Input(placeholder=t("cockpit.memory.add_placeholder"), id="add-memory-input")
            yield Select(
                [
                    (t("cockpit.memory.type_episodic"), "episodic"),
                    (t("cockpit.memory.type_semantic"), "semantic"),
                    (t("cockpit.memory.type_procedural"), "procedural"),
                ],
                value="episodic",
                allow_blank=False,
                id="add-memory-type",
            )
            with Horizontal(id="add-memory-actions"):
                yield Button(t("cockpit.memory.add_cancel"), id="add-memory-cancel")
                yield Button(t("cockpit.memory.add_submit"), variant="primary", id="add-memory-submit")

    def on_mount(self) -> None:
        try:
            self.query_one("#add-memory-input", Input).focus()
        except Exception:
            pass

    def _submit(self) -> None:
        content = self.query_one("#add-memory-input", Input).value.strip()
        if not content:
            try:
                self.query_one("#add-memory-title", Static).update(
                    Text(t("cockpit.memory.add_empty"), style="red"),
                )
                self.query_one("#add-memory-input", Input).focus()
            except Exception:
                pass
            return
        sel = self.query_one("#add-memory-type", Select)
        mem_type = "episodic" if sel.value is Select.BLANK else str(sel.value)
        self.dismiss((content, mem_type))

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "add-memory-input":
            self._submit()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "add-memory-submit":
            self._submit()
        elif event.button.id == "add-memory-cancel":
            self.action_cancel()

    def action_cancel(self) -> None:
        self.dismiss(None)


class MemorySearchPrompt(ModalScreen):
    """记忆搜索输入弹层（/ 快捷搜索）。"""

    BINDINGS = [Binding("escape", "cancel", "Cancel", show=False, priority=True)]

    DEFAULT_CSS = f"""
    MemorySearchPrompt {{ align: center middle; background: {theme.BG} 65%; }}
    MemorySearchPrompt > #mem-search-box {{
        width: 60%; height: auto; background: {theme.SURFACE};
        border: heavy {theme.BORDER_FOCUS}; padding: 1 2;
    }}
    """

    def __init__(self, current: str = "") -> None:
        super().__init__()
        self._current = current

    def compose(self) -> ComposeResult:
        with Vertical(id="mem-search-box"):
            yield Static(t("cockpit.memory.search_title"), id="mem-search-title")
            yield Input(
                value=self._current,
                placeholder=t("cockpit.memory.search_placeholder"),
                id="mem-search-input",
            )

    def on_mount(self) -> None:
        self.query_one("#mem-search-input", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip())

    def action_cancel(self) -> None:
        self.dismiss(None)


def _trace_status(tr: dict[str, Any]) -> str:
    if tr.get("forgotten"):
        return "forgotten"
    explicit = tr.get("status")
    if explicit in ("active", "consolidated", "fading", "forgotten"):
        return str(explicit)
    if tr.get("consolidated"):
        return "consolidated"
    raw_strength = tr.get("strength")
    if raw_strength is not None:
        try:
            if float(raw_strength) < 0.35:
                return "fading"
        except (TypeError, ValueError):
            pass
    return "active"


def _strength_bar_text(strength: Any, status: str) -> Text:
    out = Text()
    if strength is None:
        return out
    try:
        val = max(0.0, min(1.0, float(strength)))
    except (TypeError, ValueError):
        return out
    filled = round(val * 5)
    bar = "█" * filled + "░" * (5 - filled)
    if status == "forgotten":
        color = theme.MEM_STATUS_FORGOTTEN
    elif val >= 0.65:
        color = theme.ACCENT_SUCCESS
    elif val >= 0.35:
        color = theme.ACCENT_WARN
    else:
        color = theme.ACCENT_ERROR
    out.append(f" {bar} {val:.2f}", style=color)
    return out


_STATUS_BADGE_MAP: dict[str, tuple[str, str, str]] = {
    "active": ("●", "cockpit.memory.status_active", theme.MEM_STATUS_ACTIVE),
    "consolidated": ("◆", "cockpit.memory.status_consolidated", theme.MEM_STATUS_CONSOLIDATED),
    "fading": ("◐", "cockpit.memory.status_fading", theme.MEM_STATUS_FADING),
    "forgotten": ("✕", "cockpit.memory.status_forgotten", theme.MEM_STATUS_FORGOTTEN),
}

_TYPE_COLOR_MAP: dict[str, str] = {
    "episodic": theme.MEM_TYPE_EPISODIC,
    "semantic": theme.MEM_TYPE_SEMANTIC,
    "procedural": theme.MEM_TYPE_PROCEDURAL,
}


class MemoryPanel(CockpitPanel):
    """Memory 面板（Ctrl+G）：彩色生命周期状态 + 分层 + 筛选 + 详情预览。"""

    DEFAULT_CSS = f"""
    {CockpitPanel.DEFAULT_CSS}
    MemoryPanel #memory-filter {{
        color: {theme.TEXT_SECONDARY};
        margin-bottom: 1;
    }}
    MemoryPanel #memory-list {{
        height: 1fr;
        min-height: 6;
    }}
    MemoryPanel #memory-list:focus > ListItem.-highlight {{
        background: {theme.SURFACE_ELEVATED};
        border-left: thick {theme.ACCENT_BRAND};
        color: {theme.TEXT_PRIMARY};
    }}
    MemoryPanel #memory-detail {{
        height: auto;
        max-height: 7;
        border-top: solid {theme.BORDER};
        background: {theme.SURFACE};
        color: {theme.TEXT_PRIMARY};
        padding: 0 1;
        margin-top: 1;
    }}
    """

    def __init__(
        self,
        gateway: GatewayClient,
        user_id: str,
        session_id: str | None = None,
    ) -> None:
        super().__init__()
        self._gateway = gateway
        self._user_id = user_id
        self._session_id = session_id
        self._traces: list[dict] = []
        self._pending: str | None = None  # "delete" | "clear"
        self._filter_type: str | None = None
        self._filter_status: str | None = None
        self._filter_layer: str | None = None
        self._filter_query: str = ""
        self.rendered_text = ""  # worker 完成前测试可读（空态）

    def panel_content(self) -> ComposeResult:
        yield Static(
            Text(t("cockpit.memory.title"), style=f"bold {theme.TEXT_PRIMARY}"),
            id="memory-title",
        )
        yield Static(t("cockpit.common.loading"), id="memory-content")
        yield Static("", id="memory-filter")
        yield Static("", id="memory-note")
        yield ListView(id="memory-list")
        yield Static(Text(t("cockpit.memory.detail_empty"), style=theme.TEXT_DIM), id="memory-detail")

    def on_mount(self) -> None:
        # review medium：阻塞 HTTP 挪 thread worker
        self.run_worker(self._fetch_memory, thread=True, exclusive=True)

    def _call_gateway_traces(self) -> list[dict] | None:
        fn = self._gateway.memory_traces
        try:
            params = inspect.signature(fn).parameters
            supports_filters = "type" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            supports_filters = False
        q_arg = self._filter_query or None
        if supports_filters:
            return fn(
                self._user_id,
                q=q_arg,
                type=self._filter_type,
                status=self._filter_status,
                layer=self._filter_layer,
            )
        raw = fn(self._user_id, q=q_arg) if "q" in getattr(inspect.signature(fn), "parameters", {}) else fn(self._user_id)
        if raw is None:
            return None
        filtered: list[dict] = []
        for tr in raw:
            if q_arg and q_arg.lower() not in str(tr.get("content", "")).lower():
                continue
            if self._filter_type and tr.get("type") != self._filter_type:
                continue
            if self._filter_status and _trace_status(tr) != self._filter_status:
                continue
            if self._filter_layer and (tr.get("layer") or "") != self._filter_layer:
                continue
            filtered.append(tr)
        return filtered

    def _fetch_memory(self) -> None:
        stats = self._gateway.memory_stats(self._user_id)
        offline_msg = t("err.offline")
        stats_error = (
            self._gateway.error_hint(offline_msg)
            if stats is None and hasattr(self._gateway, "error_hint")
            else offline_msg
        )
        traces = self._call_gateway_traces()
        traces_error = (
            self._gateway.error_hint(offline_msg)
            if traces is None and hasattr(self._gateway, "error_hint")
            else offline_msg
        )
        try:
            self.app.call_from_thread(
                self._schedule_render,
                stats,
                traces,
                stats_error=stats_error,
                traces_error=traces_error,
            )
        except Exception:
            pass

    def _schedule_render(
        self,
        stats: dict | None,
        traces: list[dict] | None,
        *,
        stats_error: str | None = None,
        traces_error: str | None = None,
    ) -> None:
        if not self.is_mounted:
            return
        self.run_worker(
            self._render_data(
                stats,
                traces,
                stats_error=stats_error,
                traces_error=traces_error,
            ),
            exclusive=False,
        )

    def _format_stats_line(self, stats: dict, traces: list[dict] | None) -> tuple[Text, str]:
        total = int(stats.get("total", 0) or 0)
        hot = int(stats.get("hot", 0) or 0)
        cold = int(stats.get("cold", 0) or 0)
        forgotten = int(stats.get("forgotten", 0) or 0)
        consolidation = int(stats.get("consolidation", 0) or 0)
        active = stats.get("active")
        fading = stats.get("fading")
        has_layer_in_traces = any(
            isinstance(tr, dict) and bool(tr.get("layer")) for tr in (traces or [])
        )
        is_single_tier = (
            stats.get("tiered") is False
            or (total > 0 and hot == 0 and cold == 0 and not has_layer_in_traces)
        )
        plain = (
            t(
                "cockpit.memory.stats_single",
                total=total,
                forgotten=forgotten,
                consolidation=consolidation,
            )
            if is_single_tier
            else t(
                "cockpit.memory.stats_tiered",
                total=total,
                hot=hot,
                cold=cold,
                forgotten=forgotten,
                consolidation=consolidation,
            )
        )
        rich_line = Text()
        if is_single_tier:
            rich_line.append(f"全部 {total}（单层存储）", style=f"bold {theme.TEXT_PRIMARY}")
        else:
            rich_line.append(f"全部 {total}", style=f"bold {theme.TEXT_PRIMARY}")
            rich_line.append(" · ", style=theme.TEXT_DIM)
            rich_line.append(f"热 {hot}", style=f"bold {theme.MEM_LAYER_HOT}")
            rich_line.append(" · ", style=theme.TEXT_DIM)
            rich_line.append(f"冷 {cold}", style=f"bold {theme.MEM_LAYER_COLD}")
        if active is not None:
            rich_line.append(" · ", style=theme.TEXT_DIM)
            rich_line.append(f"● {t('cockpit.memory.status_active')} {active}", style=theme.MEM_STATUS_ACTIVE)
        rich_line.append(" · ", style=theme.TEXT_DIM)
        rich_line.append(f"◆ 巩固 {consolidation}", style=theme.MEM_STATUS_CONSOLIDATED)
        if fading is not None:
            rich_line.append(" · ", style=theme.TEXT_DIM)
            rich_line.append(f"◐ {t('cockpit.memory.status_fading')} {fading}", style=theme.MEM_STATUS_FADING)
        rich_line.append(" · ", style=theme.TEXT_DIM)
        rich_line.append(f"✕ 遗忘 {forgotten}", style=theme.MEM_STATUS_FORGOTTEN)
        return rich_line, plain

    def _render_filter_bar(self) -> None:
        all_lbl = t("cockpit.memory.filter_all")
        txt = Text()
        txt.append(
            t(
                "cockpit.memory.filter_bar",
                type_f=self._filter_type or all_lbl,
                status_f=self._filter_status or all_lbl,
                layer_f=(self._filter_layer or all_lbl).upper() if self._filter_layer else all_lbl,
                query_f=self._filter_query or "—",
            ),
            style=theme.TEXT_SECONDARY,
        )
        try:
            self.query_one("#memory-filter", Static).update(txt)
        except Exception:
            pass

    @staticmethod
    def _format_trace_row(tr: dict[str, Any]) -> Text:
        status = _trace_status(tr)
        icon, label_key, status_color = _STATUS_BADGE_MAP.get(
            status, ("●", "cockpit.memory.status_active", theme.MEM_STATUS_ACTIVE)
        )
        mtype = str(tr.get("type", "?"))
        type_color = _TYPE_COLOR_MAP.get(mtype, theme.TEXT_SECONDARY)
        layer = tr.get("layer")

        row = Text()
        row.append(f"{icon} {t(label_key)}", style=f"bold {status_color}")
        row.append(" ")
        row.append("[", style=theme.TEXT_DIM)
        row.append(mtype, style=f"bold {type_color}")
        if layer:
            layer_color = theme.MEM_LAYER_HOT if layer == "hot" else theme.MEM_LAYER_COLD
            row.append("/", style=theme.TEXT_DIM)
            row.append(str(layer), style=f"bold {layer_color}")
        row.append("]", style=theme.TEXT_DIM)
        row.append_text(_strength_bar_text(tr.get("strength"), status))
        row.append(" ")
        snippet = str(tr.get("content", "")).replace("\n", " ")[:60]
        content_style = f"dim strike {theme.TEXT_DIM}" if status == "forgotten" else theme.TEXT_PRIMARY
        row.append(snippet, style=content_style)
        if tr.get("forgotten"):
            row.append(t("cockpit.memory.forgotten_tag"), style=theme.MEM_STATUS_FORGOTTEN)
        return row

    def _update_detail(self, index: int | None) -> None:
        try:
            detail_widget = self.query_one("#memory-detail", Static)
        except Exception:
            return
        if index is None or not (0 <= index < len(self._traces)):
            detail_widget.update(Text(t("cockpit.memory.detail_empty"), style=theme.TEXT_DIM))
            return
        tr = self._traces[index]
        status = _trace_status(tr)
        icon, label_key, status_color = _STATUS_BADGE_MAP.get(
            status, ("●", "cockpit.memory.status_active", theme.MEM_STATUS_ACTIVE)
        )
        mtype = str(tr.get("type", "?"))
        layer = tr.get("layer") or "single"
        header = Text()
        header.append(f"{icon} {t(label_key)}", style=f"bold {status_color}")
        header.append(f"  [{mtype} / {layer}]", style=theme.TEXT_SECONDARY)
        if tr.get("strength") is not None:
            header.append_text(_strength_bar_text(tr.get("strength"), status))
        meta_parts: list[str] = []
        if tr.get("id"):
            meta_parts.append(f"id={str(tr['id'])[:12]}")
        if tr.get("access_count") is not None:
            meta_parts.append(f"hits={tr['access_count']}")
        if tr.get("source"):
            meta_parts.append(f"src={tr['source']}")
        if tr.get("created_at"):
            meta_parts.append(f"created={str(tr['created_at'])[:19]}")
        if meta_parts:
            header.append(f"  ({' · '.join(meta_parts)})", style=theme.TEXT_DIM)

        body = Text(str(tr.get("content", "")), style=theme.TEXT_PRIMARY)
        detail_widget.update(Text("\n").join([header, body]))

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        if getattr(event.list_view, "id", "") == "memory-list":
            self._update_detail(event.list_view.index)

    async def _render_data(
        self,
        stats: dict | None,
        traces: list[dict] | None,
        *,
        stats_error: str | None = None,
        traces_error: str | None = None,
    ) -> None:
        heading = Text(t("cockpit.memory.heading"), style=f"bold {theme.ACCENT_BRAND}")
        lines = [heading]
        plain_lines = [t("cockpit.memory.heading")]
        if stats is None:
            hint = stats_error or (
                self._gateway.error_hint(t("err.offline"))
                if hasattr(self._gateway, "error_hint")
                else t("err.offline")
            )
            lines.append(Text(hint, style=theme.TEXT_DIM))
            plain_lines.append(hint)
        else:
            rich_stats, plain_stats = self._format_stats_line(stats, traces)
            lines.append(rich_stats)
            plain_lines.append(plain_stats)
        self.rendered_text = "\n".join(plain_lines)
        self.query_one("#memory-content", Static).update(Text("\n").join(lines))
        self._render_filter_bar()

        lv = self.query_one("#memory-list", ListView)
        await lv.clear()
        if traces is None:
            self._traces = []
            if stats is not None:
                err_hint = traces_error or t("err.offline")
                await lv.append(ListItem(Label(Text(t("cockpit.memory.traces_failed", err=err_hint), style=theme.ACCENT_ERROR))))
            else:
                await lv.append(ListItem(Label(Text(t("cockpit.memory.empty"), style=theme.TEXT_DIM))))
        elif not traces:
            self._traces = []
            await lv.append(ListItem(Label(Text(t("cockpit.memory.empty"), style=theme.TEXT_DIM))))
        else:
            self._traces = list(traces)[:50]
            for tr in self._traces:
                await lv.append(ListItem(Label(self._format_trace_row(tr))))
        try:
            if self._traces and lv.index is None:
                lv.index = 0  # 聚焦不自动高亮——d 需要 index
            self._update_detail(lv.index if self._traces else None)
            lv.focus()
        except Exception:
            pass

    # ---- 删除 / 清空 / 筛选（surface-parity）----

    def _note(self, text: Text) -> None:
        try:
            self.query_one("#memory-note", Static).update(text)
        except Exception:
            pass

    def _current_index(self) -> int | None:
        try:
            lv = self.query_one("#memory-list", ListView)
            return lv.index
        except Exception:
            return None

    async def on_key(self, event: events.Key) -> None:
        if event.key == "escape":
            return  # 走 BINDINGS 的 dismiss_panel
        if self._pending is not None:
            pending = self._pending
            self._pending = None
            if event.key == "y":
                if pending == "delete":
                    self._do_delete()
                else:
                    self._do_clear()
            else:
                self._note(Text(t("cockpit.common.cancelled"), style=theme.TEXT_DIM))
            event.stop()
            return
        if event.key == "t":
            cycle = [None, "episodic", "semantic", "procedural"]
            idx = cycle.index(self._filter_type) if self._filter_type in cycle else 0
            self._filter_type = cycle[(idx + 1) % len(cycle)]
            self.run_worker(self._fetch_memory, thread=True, exclusive=True)
            event.stop()
        elif event.key == "f":
            cycle = [None, "active", "consolidated", "fading", "forgotten"]
            idx = cycle.index(self._filter_status) if self._filter_status in cycle else 0
            self._filter_status = cycle[(idx + 1) % len(cycle)]
            self.run_worker(self._fetch_memory, thread=True, exclusive=True)
            event.stop()
        elif event.key == "l":
            cycle = [None, "hot", "cold"]
            idx = cycle.index(self._filter_layer) if self._filter_layer in cycle else 0
            self._filter_layer = cycle[(idx + 1) % len(cycle)]
            self.run_worker(self._fetch_memory, thread=True, exclusive=True)
            event.stop()
        elif event.key == "slash":
            self.app.push_screen(MemorySearchPrompt(self._filter_query), self._on_search_query)
            event.stop()
        elif event.key == "r":
            self.run_worker(self._fetch_memory, thread=True, exclusive=True)
            event.stop()
        elif event.key == "a":
            self.app.push_screen(AddMemoryPrompt(), self._on_add_memory)
            event.stop()
        elif event.key == "s":
            self._do_consolidate()
            event.stop()
        elif event.key == "d":
            index = self._current_index()
            if index is not None and 0 <= index < len(self._traces):
                self._pending = "delete"
                self._note(Text(t("cockpit.memory.confirm_delete"), style=theme.ACCENT_WARN))
            event.stop()
        elif event.key == "c":
            self._pending = "clear"
            self._note(Text(
                t("cockpit.memory.confirm_clear", user_id=self._user_id),
                style=theme.ACCENT_WARN,
            ))
            self.run_worker(self._preview_clear, thread=True, exclusive=True)
            event.stop()

    def _on_search_query(self, query: str | None) -> None:
        if query is None:
            return
        self._filter_query = query
        self.run_worker(self._fetch_memory, thread=True, exclusive=True)

    def _on_add_memory(self, payload: tuple[str, str] | None) -> None:
        if payload is None:
            return
        content, memory_type = payload
        self._note(Text(t("cockpit.memory.adding"), style=theme.ACCENT_BRAND))

        def _run() -> None:
            created = self._gateway.create_memory_trace(
                content,
                memory_type=memory_type,
                user_id=self._user_id,
            )
            self.app.call_from_thread(self._after_add_memory, created)

        self.run_worker(_run, thread=True, exclusive=True)

    def _after_add_memory(self, created: dict | None) -> None:
        if created is None:
            hint = (
                self._gateway.error_hint(t("cockpit.memory.add_failed"))
                if hasattr(self._gateway, "error_hint")
                else t("cockpit.memory.add_failed")
            )
            self._note(Text(hint, style=theme.ACCENT_ERROR))
            return
        self._note(Text(t("cockpit.memory.added"), style=theme.ACCENT_SUCCESS))
        self.run_worker(self._fetch_memory, thread=True, exclusive=True)

    def _do_consolidate(self) -> None:
        self._note(Text(t("cockpit.memory.consolidating"), style=theme.ACCENT_BRAND))

        def _run() -> None:
            res = self._gateway.consolidate_memory(
                session_id=self._session_id,
                user_id=self._user_id,
                force=True,
            )
            self.app.call_from_thread(self._after_consolidate, res)

        self.run_worker(_run, thread=True, exclusive=True)

    def _after_consolidate(self, res: dict | None) -> None:
        if res is None:
            hint = (
                self._gateway.error_hint(t("cockpit.memory.consolidate_failed"))
                if hasattr(self._gateway, "error_hint")
                else t("cockpit.memory.consolidate_failed")
            )
            self._note(Text(hint, style=theme.ACCENT_ERROR))
            return
        encoded = int(res.get("encoded_count", 0) or 0)
        consolidated = int(res.get("consolidated", 0) or 0)
        self._note(Text(
            t("cockpit.memory.consolidated", encoded=encoded, consolidated=consolidated),
            style=theme.ACCENT_SUCCESS,
        ))
        self.run_worker(self._fetch_memory, thread=True, exclusive=True)

    def _preview_clear(self) -> None:
        preview = self._gateway.memory_delete(user_id=self._user_id, preview=True)
        count = (preview or {}).get("count", "?")
        self.app.call_from_thread(
            self._note,
            Text(t("cockpit.memory.clear_preview", count=count), style=theme.ACCENT_WARN),
        )

    def _do_delete(self) -> None:
        index = self._current_index()
        if index is None or not (0 <= index < len(self._traces)):
            return
        trace_id = self._traces[index].get("id")

        def _run() -> None:
            result = self._gateway.memory_delete(trace_id=trace_id)
            self.app.call_from_thread(self._after_mutation, result)

        self.run_worker(_run, thread=True, exclusive=True)

    def _do_clear(self) -> None:
        def _run() -> None:
            result = self._gateway.memory_delete(user_id=self._user_id)
            self.app.call_from_thread(self._after_mutation, result)

        self.run_worker(_run, thread=True, exclusive=True)

    def _after_mutation(self, result: dict | None) -> None:
        if result is None:
            self._note(Text(t("cockpit.memory.mutation_failed"), style=theme.ACCENT_ERROR))
            return
        deleted = result.get("deleted")
        if deleted is None:
            deleted = result.get("count", "?")
        self._note(Text(t("cockpit.memory.deleted", count=deleted), style=theme.ACCENT_SUCCESS))
        self.run_worker(self._fetch_memory, thread=True, exclusive=True)


class InspectorPanel(CockpitPanel):
    """Inspector（Ctrl+U）：模型/模式/能力 + Context 预算。"""

    BINDINGS = [
        Binding("escape", "dismiss_panel", "Close", show=False, priority=True),
        Binding("r", "refresh_panel", "Refresh", show=False),
    ]

    def __init__(self, gateway: GatewayClient, cli_state: dict[str, Any]) -> None:
        super().__init__()
        self._gateway = gateway
        self._cli_state = cli_state
        self.rendered_text = ""  # 测试可读（worker 完成前空态）

    def panel_content(self) -> ComposeResult:
        yield Static(t("cockpit.inspector.title"), id="inspector-title")
        yield Static(t("cockpit.common.loading"), id="inspector-content")

    def on_mount(self) -> None:
        # review medium：阻塞 HTTP 挪 thread worker
        self.run_worker(lambda: self._fetch_status(refresh=False), thread=True, exclusive=True)

    def action_refresh_panel(self) -> None:
        """按 r 强制刷新网关能力矩阵与运行状态。"""
        try:
            self.query_one("#inspector-content", Static).update(t("cockpit.common.refreshing"))
        except Exception:
            pass
        self.run_worker(lambda: self._fetch_status(refresh=True), thread=True, exclusive=True)

    def _fetch_status(self, *, refresh: bool = False) -> None:
        status = self._gateway.status()
        offline_msg = t("err.offline")
        status_error = (
            self._gateway.error_hint(offline_msg)
            if status is None and hasattr(self._gateway, "error_hint")
            else offline_msg
        )
        # 严格经由 Gateway GET /capabilities 获取服务端能力矩阵，不再回退本机 build_report
        report: Any = None
        caps_error = offline_msg
        caps_payload: Any = None
        if hasattr(self._gateway, "capabilities"):
            caps_payload = _call_capabilities_on(self._gateway, refresh=refresh)
            if caps_payload is None and hasattr(self._gateway, "error_hint"):
                caps_error = self._gateway.error_hint(offline_msg)
        if isinstance(caps_payload, dict) and isinstance(caps_payload.get("capabilities"), list):
            from types import SimpleNamespace

            report = SimpleNamespace(
                deployment=caps_payload.get("deployment"),
                capabilities=[
                    SimpleNamespace(
                        label=str(c.get("label") or c.get("name") or "?"),
                        state=str(c.get("state") or "off"),
                        detail=str(c.get("detail") or ""),
                    )
                    for c in caps_payload["capabilities"]
                    if isinstance(c, dict)
                ],
            )
        try:
            self.app.call_from_thread(
                self._render_data,
                status,
                report,
                status_error=status_error,
                caps_error=caps_error,
            )
        except Exception:
            pass

    def _render_data(
        self,
        status: dict | None,
        report: Any = None,
        *,
        status_error: str | None = None,
        caps_error: str | None = None,
    ) -> None:
        lines = [Text(t("cockpit.inspector.heading"), style="bold")]
        session_model = self._cli_state.get("model")
        session_provider = (self._cli_state.get("provider") or "").strip()
        session_mode = self._cli_state.get("mode")

        if status is None:
            hint = status_error or (
                self._gateway.error_hint(t("err.offline"))
                if hasattr(self._gateway, "error_hint")
                else t("err.offline")
            )
            lines.append(Text(hint, style="dim"))
            model_disp = (
                f"{session_provider}/{session_model}"
                if session_provider and session_model and "/" not in str(session_model)
                else (session_model or "?")
            )
            lines.append(Text(t("cockpit.inspector.session_model", model=model_disp)))
            if session_mode:
                lines.append(Text(t("cockpit.inspector.session_mode", mode=session_mode)))
        else:
            gw_model = status.get("model") or "?"
            gw_provider = (status.get("provider") or "").strip()
            gw_mode_raw = status.get("mode") or "?"
            gw_mode_norm = "default" if gw_mode_raw == "lightweight" else gw_mode_raw

            eff_model = session_model or gw_model
            eff_provider = session_provider or gw_provider
            model_disp = (
                f"{eff_provider}/{eff_model}"
                if eff_provider and "/" not in str(eff_model)
                else str(eff_model)
            )
            if (session_model and session_model != gw_model) or (
                session_provider and session_provider != gw_provider
            ):
                gw_disp = f"{gw_provider}/{gw_model}" if gw_provider else str(gw_model)
                lines.append(
                    Text(
                        t(
                            "cockpit.inspector.model_override",
                            model=model_disp,
                            gw_model=gw_disp,
                        )
                    )
                )
            else:
                lines.append(Text(t("cockpit.inspector.model", model=model_disp)))

            eff_mode = session_mode or gw_mode_norm
            if session_mode and session_mode != gw_mode_norm:
                lines.append(
                    Text(
                        t(
                            "cockpit.inspector.mode_override",
                            mode=eff_mode,
                            gw_mode=gw_mode_raw,
                        )
                    )
                )
            else:
                lines.append(Text(t("cockpit.inspector.mode", mode=eff_mode)))

            lines.append(Text(t("cockpit.inspector.skills_count", count=len(status.get("skills") or []))))
            lines.append(Text(t("cockpit.inspector.mcp_count", count=len(status.get("mcp") or []))))

        ma = (
            (status.get("multiagent") if isinstance(status, dict) else None)
            or self._cli_state.get("multiagent")
            or {}
        )
        if isinstance(ma, dict) and ma:
            if ma.get("enabled", True):
                specs = ",".join(str(s) for s in (ma.get("specialists") or ["subagent"]))
                conc = ma.get("max_concurrent", 3)
                scope = "Expert" if ma.get("expert_only", True) else "All"
                summary = f"on ({specs} · max={conc} · {scope})"
            else:
                summary = "off"
            lines.append(Text(t("cockpit.inspector.multiagent", summary=summary)))

        tokens = self._cli_state.get("current_tokens") or 0
        window_override = self._cli_state.get("context_window")
        window = window_override or self._cli_state.get("current_window") or 0
        if window:
            pct = (tokens / window * 100) if window_override else (
                (self._cli_state.get("current_fraction") or 0) * 100
            )
            lines.append(
                Text(
                    t(
                        "cockpit.inspector.context_line",
                        tokens=tokens,
                        window=window,
                        pct=pct,
                    )
                )
            )

        # runtime-knobs：三旋钮当前值与来源（manual=本会话设置 / auto=缺省）
        rounds = self._cli_state.get("max_loop_steps")
        effort = self._cli_state.get("reasoning_effort")
        # spec runtime-knobs：思考强度条目 MUST 标注当前 provider 是否支持；优先校验会话覆盖的 provider
        gw_prov_lower = (
            (status.get("provider") if isinstance(status, dict) else None) or ""
        ).strip().lower()
        session_prov_lower = session_provider.lower()
        supported = ""
        if session_prov_lower and session_prov_lower != gw_prov_lower:
            try:
                from engram.backend.agents.config.reasoning_effort import effort_kwargs

                supported = "" if effort_kwargs(session_prov_lower, "low") else t("cockpit.inspector.effort_unsupported")
            except Exception:
                supported = ""
        else:
            effort_flag = (
                status.get("reasoning_effort_supported")
                if isinstance(status, dict) and "reasoning_effort_supported" in status
                else self._cli_state.get("reasoning_effort_supported")
            )
            if effort_flag is False:
                supported = t("cockpit.inspector.effort_unsupported")
            elif effort_flag is None:
                prov = session_prov_lower or gw_prov_lower
                if prov:
                    try:
                        from engram.backend.agents.config.reasoning_effort import effort_kwargs

                        supported = "" if effort_kwargs(prov, "low") else t("cockpit.inspector.effort_unsupported")
                    except Exception:
                        supported = ""
        lines.append(
            Text(
                t(
                    "cockpit.inspector.knobs_line",
                    rounds=f"manual: {rounds}" if rounds else "auto",
                    effort=f"manual: {effort}" if effort else t("cockpit.inspector.knobs_effort_auto"),
                    supported=supported,
                    window=f"manual: {window_override}" if window_override else "auto",
                )
            )
        )

        if report is not None:
            lines.append(Text(""))
            lines.extend(capability_lines(report))
        else:
            lines.append(Text(""))
            lines.append(
                Text(
                    t("cockpit.inspector.caps_unavailable", err=caps_error or t("err.offline")),
                    style="dim",
                )
            )
            lines.append(Text(t("cockpit.inspector.caps_retry"), style="dim"))
        self.rendered_text = "\n".join(str(line) for line in lines)
        self.query_one("#inspector-content", Static).update(Text("\n").join(lines))
