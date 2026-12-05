"""GatewaySupervisor — 本地 Gateway 托管生命周期管理器（Phase 1）。

设计契约（openspec/changes/gateway-runtime-poc/design.md Decision 3）：
- 跨进程排他文件锁（`.engram/gateway.lock`）：并发本地客户端仅拉起一个网关实例；
- 受限 ACL 原子写 `.engram/gateway.runtime.json`：先写同目录临时文件 → 收紧权限
  （POSIX 0600；Windows `icacls` 仅保留当前用户 `(M)` 读写删除权限并移除继承）→ `os.replace`；
- PID 复用防护：联合校验 `pid` + `process_create_time`（误差 ≤ 2s）+ `GET /health`
  `instance_id` + Token 探测；任一失败则持锁清理陈旧状态文件；
- 端口冲突诊断：若目标回环端口被非 Engram 服务占用，快速返回诊断错误，不复用也不关闭；
- 早退诊断日志透出：子进程启动阶段提前退出时，透出 stderr/stdout 末尾日志；
- 多客户端租约与 Windows 优雅停机回收：仅当 `managed=True` 且活跃租约归零时，发送
  带 Bearer Token 的 `POST /internal/shutdown` 等待 3s 优雅退出，超时则强杀兜底。

注意：本地 `.engram/gateway.runtime.json` 仅支持当前宿主机登录用户作用域复用，
不支持同一工作区多 OS 用户共享。
"""

from __future__ import annotations

import getpass
import json
import logging
import os
import secrets
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from engram.backend.app.gateway.auth import generate_auth_token, is_loopback_host

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parents[4]
_CREATE_TIME_TOLERANCE_SECONDS = 2.0


class GatewaySupervisorError(RuntimeError):
    """Gateway 托管/连接基类错误（CLI 退出码 2）。"""


class GatewayPortConflictError(GatewaySupervisorError):
    """目标端口已被非 Engram 进程占用。"""


class GatewayStartError(GatewaySupervisorError):
    """托管本地 Gateway 启动失败或提前退出。"""


class GatewayRemoteUnreachableError(GatewaySupervisorError):
    """远端（非回环）Gateway 不可达或鉴权失败。"""


@dataclass(frozen=True)
class GatewayConnectionInfo:
    url: str
    token: str | None
    managed: bool
    instance_id: str | None = None
    lease_id: str | None = None
    pid: int | None = None


class _CrossProcessFileLock:
    """跨进程排他文件锁（Windows msvcrt / POSIX fcntl）。"""

    def __init__(self, lock_path: Path, timeout: float = 15.0) -> None:
        self._path = lock_path
        self._timeout = timeout
        self._fh: Any = None

    def __enter__(self) -> _CrossProcessFileLock:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self._path, "a+b")
        # 确保文件至少 1 字节（msvcrt.locking 对 0 字节文件边界处理不一致）
        self._fh.seek(0, os.SEEK_END)
        if self._fh.tell() == 0:
            self._fh.write(b"0")
            self._fh.flush()
        self._fh.seek(0)

        deadline = time.monotonic() + self._timeout
        while True:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.monotonic() >= deadline:
                    self._fh.close()
                    self._fh = None
                    raise GatewaySupervisorError(
                        f"Timed out waiting for gateway lock: {self._path}"
                    )
                time.sleep(0.05)

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self._fh is None:
            return
        try:
            self._fh.seek(0)
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                self._fh.close()
            finally:
                self._fh = None


def _get_process_create_time(pid: int) -> float | None:
    """获取进程创建时间戳（秒）；进程不存在或不可访问返回 None。"""
    if pid <= 0:
        return None
    try:
        import psutil

        proc = psutil.Process(pid)
        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
            return None
        return float(proc.create_time())
    except Exception:
        return None


def _is_same_process(
    pid: int | None,
    recorded_create_time: float | None,
    *,
    tolerance: float = _CREATE_TIME_TOLERANCE_SECONDS,
) -> bool:
    if not pid or pid <= 0:
        return False
    actual = _get_process_create_time(pid)
    if actual is None:
        return False
    if recorded_create_time is not None:
        if abs(actual - float(recorded_create_time)) > tolerance:
            return False
    return True


def _restrict_file_permissions(path: Path) -> None:
    """收紧状态文件权限：POSIX chmod 0600；Windows icacls 仅保留当前用户 (M) 读写删除权限。"""
    if sys.platform != "win32":
        os.chmod(path, 0o600)
        return
    try:
        user = getpass.getuser()
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.run(
            [
                "icacls",
                str(path),
                "/inheritance:r",
                "/grant:r",
                f"{user}:(M)",
            ],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
            timeout=5.0,
        )
    except Exception as exc:
        logger.debug("icacls permission restriction skipped for %s: %s", path, exc)


def _atomic_write_restricted_json(path: Path, data: dict[str, Any]) -> None:
    """同目录临时文件 -> 收紧 ACL -> os.replace 原子写入。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    tmp_path = path.parent / tmp_name
    encoded = json.dumps(data, ensure_ascii=False, indent=2)
    try:
        if sys.platform != "win32":
            fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(encoded)
                fh.flush()
                os.fsync(fh.fileno())
        else:
            with open(tmp_path, "w", encoding="utf-8") as fh:
                fh.write(encoded)
                fh.flush()
                os.fsync(fh.fileno())
            _restrict_file_permissions(tmp_path)
        os.replace(tmp_path, path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def resolve_gateway_token(
    url: str | None = None,
    *,
    runtime_dir: Path | None = None,
) -> str | None:
    """解析目标 Gateway 对应的 Bearer Token（供 TUI 驾驶舱等只读客户端无感鉴权）。

    优先级：
    1. 环境变量 `ENGRAM_GATEWAY_AUTH_TOKEN`；
    2. 本机回环地址时，读取受限 ACL 的 `.engram/gateway.runtime.json` 中存活实例的 token。
    """
    env_token = os.environ.get("ENGRAM_GATEWAY_AUTH_TOKEN", "").strip()
    if env_token:
        return env_token

    target_url = (
        url
        or os.environ.get("ENGRAM_GATEWAY_URL", "").strip()
        or "http://127.0.0.1:8000"
    ).rstrip("/")
    parsed = urlparse(target_url)
    host = parsed.hostname or "127.0.0.1"
    if not is_loopback_host(host):
        return None

    rdir = Path(runtime_dir) if runtime_dir is not None else (_PROJECT_ROOT / ".engram")
    state = _read_json_safe(rdir / "gateway.runtime.json")
    if state is None:
        return None
    if str(state.get("url", "")).rstrip("/") != target_url:
        return None
    if not _is_same_process(state.get("pid"), state.get("process_create_time")):
        return None
    token = str(state.get("token") or "").strip()
    return token or None


def _is_tcp_port_open(host: str, port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _probe_health(url: str, timeout: float = 1.5) -> tuple[str, dict[str, Any] | None]:
    """探测 GET /health。

    返回状态元组：
    - ("engram", payload): 目标为 Engram Gateway
    - ("foreign", None): 目标有 HTTP 响应但非 Engram Gateway
    - ("unreachable", None): 连接失败
    """
    try:
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            resp = client.get(f"{url.rstrip('/')}/health")
        if resp.status_code == 200:
            try:
                body = resp.json()
            except ValueError:
                return ("foreign", None)
            if (
                isinstance(body, dict)
                and body.get("service") == "engram-gateway"
                and body.get("instance_id")
            ):
                return ("engram", body)
        return ("foreign", None)
    except httpx.HTTPError:
        return ("unreachable", None)


def _probe_auth(url: str, token: str | None, timeout: float = 1.5) -> bool:
    """用 Bearer Token 探测受保护端点（GET /sessions），确认鉴权一致。"""
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            resp = client.get(f"{url.rstrip('/')}/sessions", headers=headers)
        return resp.status_code == 200
    except httpx.HTTPError:
        return False


def _prune_dead_leases(leases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    alive: list[dict[str, Any]] = []
    for item in leases:
        if not isinstance(item, dict):
            continue
        pid = item.get("pid")
        ctime = item.get("create_time")
        if _is_same_process(pid, ctime):
            alive.append(item)
    return alive


def _read_tail(path: Path, max_chars: int = 2000) -> str:
    if not path.is_file():
        return ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        return text[-max_chars:].strip()
    except OSError:
        return ""


def _terminate_pid(pid: int) -> None:
    try:
        import psutil

        proc = psutil.Process(pid)
        proc.terminate()
        try:
            proc.wait(timeout=1.5)
        except psutil.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=1.5)
    except Exception:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


class GatewaySupervisor:
    """管理本机回环 Gateway 的按需拉起、复用、租约计数与优雅回收。"""

    def __init__(
        self,
        url: str | None = None,
        *,
        auth_token: str | None = None,
        runtime_dir: Path | None = None,
        startup_timeout: float = 45.0,
        shutdown_timeout: float = 3.0,
        lock_timeout: float = 15.0,
        spawn_cmd_builder: Callable[[str, int], list[str]] | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> None:
        raw_url = (
            url
            or os.environ.get("ENGRAM_GATEWAY_URL", "").strip()
            or "http://127.0.0.1:8000"
        )
        self.url = raw_url.rstrip("/")
        parsed = urlparse(self.url)
        self.host = parsed.hostname or "127.0.0.1"
        self.port = parsed.port or (443 if parsed.scheme == "https" else 80)
        self._explicit_token = (
            auth_token
            if auth_token is not None
            else os.environ.get("ENGRAM_GATEWAY_AUTH_TOKEN", "").strip() or None
        )
        self.runtime_dir = Path(runtime_dir) if runtime_dir is not None else (_PROJECT_ROOT / ".engram")
        self.state_path = self.runtime_dir / "gateway.runtime.json"
        self.lock_path = self.runtime_dir / "gateway.lock"
        self.log_path = self.runtime_dir / "gateway.supervisor.log"
        self.startup_timeout = startup_timeout
        self.shutdown_timeout = shutdown_timeout
        self.lock_timeout = lock_timeout
        self._spawn_cmd_builder = spawn_cmd_builder
        self._extra_env = dict(extra_env or {})
        self._connection: GatewayConnectionInfo | None = None

    @property
    def is_loopback(self) -> bool:
        return is_loopback_host(self.host)

    @property
    def connection(self) -> GatewayConnectionInfo | None:
        return self._connection

    def __enter__(self) -> GatewayConnectionInfo:
        return self.ensure_running()

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.release()

    def ensure_running(self) -> GatewayConnectionInfo:
        """确保目标 Gateway 可用：远端仅探测，本机回环按需拉起或复用并登记租约。"""
        if not self.is_loopback:
            kind, health = _probe_health(self.url)
            if kind != "engram" or health is None:
                raise GatewayRemoteUnreachableError(
                    f"Remote gateway unreachable or invalid at {self.url}"
                )
            if not _probe_auth(self.url, self._explicit_token):
                raise GatewayRemoteUnreachableError(
                    f"Authentication failed for remote gateway at {self.url} "
                    "(check ENGRAM_GATEWAY_AUTH_TOKEN)"
                )
            conn = GatewayConnectionInfo(
                url=self.url,
                token=self._explicit_token,
                managed=False,
                instance_id=str(health.get("instance_id")),
                lease_id=None,
                pid=None,
            )
            self._connection = conn
            return conn

        with _CrossProcessFileLock(self.lock_path, timeout=self.lock_timeout):
            return self._ensure_local_locked()

    def _ensure_local_locked(self) -> GatewayConnectionInfo:
        my_pid = os.getpid()
        my_ctime = _get_process_create_time(my_pid)
        lease_id = f"lease-{uuid.uuid4().hex[:12]}"
        my_lease = {"lease_id": lease_id, "pid": my_pid, "create_time": my_ctime}

        # 1. 尝试校验并复用状态文件中的既有托管实例
        state = _read_json_safe(self.state_path)
        if state is not None:
            if self._validate_state(state):
                leases = _prune_dead_leases(list(state.get("leases") or []))
                leases.append(my_lease)
                state["leases"] = leases
                _atomic_write_restricted_json(self.state_path, state)
                conn = GatewayConnectionInfo(
                    url=self.url,
                    token=state.get("token"),
                    managed=bool(state.get("managed", True)),
                    instance_id=state.get("instance_id"),
                    lease_id=lease_id,
                    pid=state.get("pid"),
                )
                self._connection = conn
                return conn
            # 陈旧或失效状态文件：清理后继续
            try:
                self.state_path.unlink(missing_ok=True)
            except OSError:
                pass

        # 2. 探测端口：区分外部 Engram 网关 vs 非 Engram 端口冲突 vs 空闲
        kind, health = _probe_health(self.url)
        if kind == "foreign":
            raise GatewayPortConflictError(
                f"Port {self.host}:{self.port} is occupied by a non-Engram HTTP service"
            )
        if kind == "engram" and health is not None:
            if not _probe_auth(self.url, self._explicit_token):
                raise GatewaySupervisorError(
                    f"An external Engram gateway is running at {self.url}, "
                    "but authentication failed (set ENGRAM_GATEWAY_AUTH_TOKEN)"
                )
            conn = GatewayConnectionInfo(
                url=self.url,
                token=self._explicit_token,
                managed=False,
                instance_id=str(health.get("instance_id")),
                lease_id=None,
                pid=None,
            )
            self._connection = conn
            return conn

        # HTTP 探测不可达，进一步确认 TCP 端口是否被非 HTTP 进程占用
        if _is_tcp_port_open(self.host, self.port):
            raise GatewayPortConflictError(
                f"Port {self.host}:{self.port} is already in use by another process"
            )

        # 3. 端口空闲 → 拉起受控本地 Gateway 子进程
        token = self._explicit_token or generate_auth_token()
        instance_id = str(uuid.uuid4())
        proc = self._spawn_gateway(token=token, instance_id=instance_id)

        deadline = time.monotonic() + self.startup_timeout
        last_health: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            rc = proc.poll()
            if rc is not None:
                tail = _read_tail(self.log_path)
                raise GatewayStartError(
                    f"Managed gateway exited early (code={rc})."
                    + (f"\n--- gateway log ---\n{tail}" if tail else "")
                )
            kind, health = _probe_health(self.url, timeout=1.0)
            if (
                kind == "engram"
                and health is not None
                and health.get("instance_id") == instance_id
                and health.get("ready") is True
                and _probe_auth(self.url, token, timeout=1.0)
            ):
                last_health = health
                break
            time.sleep(0.1)

        if last_health is None:
            rc = proc.poll()
            if rc is None:
                _terminate_pid(proc.pid)
            tail = _read_tail(self.log_path)
            raise GatewayStartError(
                f"Managed gateway did not become ready within {self.startup_timeout}s at {self.url}."
                + (f"\n--- gateway log ---\n{tail}" if tail else "")
            )

        try:
            proc_ctime = _get_process_create_time(proc.pid)
            new_state = {
                "pid": proc.pid,
                "process_create_time": proc_ctime,
                "instance_id": instance_id,
                "url": self.url,
                "managed": True,
                "token": token,
                "leases": [my_lease],
            }
            _atomic_write_restricted_json(self.state_path, new_state)
        except Exception:
            _terminate_pid(proc.pid)
            raise
        conn = GatewayConnectionInfo(
            url=self.url,
            token=token,
            managed=True,
            instance_id=instance_id,
            lease_id=lease_id,
            pid=proc.pid,
        )
        self._connection = conn
        return conn

    def _validate_state(self, state: dict[str, Any]) -> bool:
        """联合校验：URL + PID/create_time + /health instance_id + Token。"""
        if str(state.get("url", "")).rstrip("/") != self.url:
            return False
        pid = state.get("pid")
        ctime = state.get("process_create_time")
        instance_id = state.get("instance_id")
        token = state.get("token")
        if not instance_id or not _is_same_process(pid, ctime):
            return False
        kind, health = _probe_health(self.url, timeout=1.2)
        if kind != "engram" or health is None or health.get("instance_id") != instance_id:
            return False
        return _probe_auth(self.url, token, timeout=1.2)

    def _spawn_gateway(self, *, token: str, instance_id: str) -> subprocess.Popen[Any]:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        if self._spawn_cmd_builder is not None:
            cmd = self._spawn_cmd_builder(self.host, self.port)
        else:
            cmd = [
                sys.executable,
                "-m",
                "engram.backend.app.gateway",
                "--host",
                self.host,
                "--port",
                str(self.port),
                "--log-level",
                "warning",
            ]
        env = os.environ.copy()
        env.update(self._extra_env)
        env["ENGRAM_GATEWAY_HOST"] = self.host
        env["ENGRAM_GATEWAY_AUTH_TOKEN"] = token
        env["ENGRAM_GATEWAY_INSTANCE_ID"] = instance_id

        log_fh = open(self.log_path, "wb")
        kwargs: dict[str, Any] = {
            "env": env,
            "stdout": log_fh,
            "stderr": subprocess.STDOUT,
            "stdin": subprocess.DEVNULL,
        }
        if sys.platform == "win32":
            flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
            kwargs["creationflags"] = flags
        else:
            kwargs["start_new_session"] = True
        try:
            proc = subprocess.Popen(cmd, **kwargs)
        finally:
            log_fh.close()
        return proc

    def release(self) -> None:
        """释放当前客户端租约；仅当 managed=True 且活跃租约归零时优雅关闭网关。"""
        conn = self._connection
        self._connection = None
        if conn is None or not conn.managed or not conn.lease_id or not self.is_loopback:
            return

        with _CrossProcessFileLock(self.lock_path, timeout=self.lock_timeout):
            state = _read_json_safe(self.state_path)
            if state is None:
                return
            if state.get("instance_id") != conn.instance_id:
                return

            remaining = [
                item
                for item in _prune_dead_leases(list(state.get("leases") or []))
                if item.get("lease_id") != conn.lease_id
            ]
            if remaining:
                state["leases"] = remaining
                _atomic_write_restricted_json(self.state_path, state)
                return

            # 租约归零且为托管进程 → 再次校验身份后优雅停机
            pid = state.get("pid")
            ctime = state.get("process_create_time")
            token = state.get("token")
            if state.get("managed") and _is_same_process(pid, ctime):
                self._graceful_shutdown(pid=int(pid), token=token)
            try:
                self.state_path.unlink(missing_ok=True)
            except OSError:
                pass

    def _graceful_shutdown(self, *, pid: int, token: str | None) -> None:
        headers: dict[str, str] = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            with httpx.Client(timeout=1.5, trust_env=False) as client:
                client.post(f"{self.url}/internal/shutdown", headers=headers)
        except httpx.HTTPError:
            pass

        deadline = time.monotonic() + self.shutdown_timeout
        while time.monotonic() < deadline:
            if _get_process_create_time(pid) is None:
                return
            time.sleep(0.1)

        # 超时强杀兜底
        _terminate_pid(pid)
