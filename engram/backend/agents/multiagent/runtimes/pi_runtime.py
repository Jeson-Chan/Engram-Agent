"""PiRuntime — RPC mode 协议实现（pi --mode rpc 子进程 + stdio JSON-RPC）。

设计（spec.md PiRuntime Requirement + design_docs/46 §10.3）:
- sync only MVP（INV#5，同 CodexRuntime/ClaudeCodeRuntime）
- 每次 invoke 启动新 pi 子进程 + 完成关闭（不做 pool）
- 传 goal + context_summary + success_criteria（决策 5：MVP 不定制 system prompt，
  靠 _build_prompt 在 user message 塞 context + 三段输出格式要求）
- Windows `.cmd`/`.ps1` 解析、受管 `models.json`（INV#8 零明文落盘）、二进制 UTF-8 JSONL、
  超时 kill + 父取消协作中止 + 流式 progress 事件透传
- 决策 1：强制走 Engram SpecialistMcpServer（--no-builtin-tools + -e engram-sandbox-bridge）
- 决策 3：凭证 env 透传（国内 provider 优先 + 自定义端点）
"""
from __future__ import annotations

import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from engram.backend.agents.multiagent.exceptions import (
    SpecialistCrashError,
    SpecialistError,
    SpecialistStartupError,
    SpecialistTimeoutError,
    SubagentCancelledError,
    SubagentError,
)
from engram.backend.agents.multiagent.installer.pi_installer import resolve_executable
from engram.backend.agents.multiagent.redaction import redact_secrets
from engram.backend.agents.multiagent.runtimes import append_sandbox_url_args
from engram.backend.agents.multiagent.runtimes.subagent_runtime import (
    _parent_cancel_var,
    _progress_emitter_var,
    get_cancel_event,
    get_current_subagent_id,
    get_subagent_workspace,
)
from engram.backend.agents.multiagent.types import (
    SpecialistRawResult,
    SpecialistRequest,
    TokenUsage,
)

logger = logging.getLogger(__name__)

_SANDBOX_LOCKS_GUARD = threading.Lock()
_SANDBOX_LOCKS: dict[str, threading.Lock] = {}


def _get_sandbox_lock(sandbox_id: str | None) -> threading.Lock:
    """Return the per-sandbox serial lock guarding concurrent Pi writes."""
    key = sandbox_id or "_no_sandbox"
    with _SANDBOX_LOCKS_GUARD:
        lock = _SANDBOX_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _SANDBOX_LOCKS[key] = lock
        return lock

_PROVIDER_ENV_VARS: dict[str, str] = {
    "deepseek": "DEEPSEEK_API_KEY",
    "kimi-coding": "KIMI_API_KEY",
    "minimax": "MINIMAX_API_KEY",
    "xiaomi": "XIAOMI_API_KEY",
    "zai": "ZAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "google": "GEMINI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "groq": "GROQ_API_KEY",
    "xai": "XAI_API_KEY",
    "mistral": "MISTRAL_API_KEY",
    "together": "TOGETHER_API_KEY",
}


def _default_managed_agent_dir() -> Path:
    """Return repo-root ``.engram/pi-agent`` path for managed ``models.json``."""
    return Path(__file__).resolve().parents[5] / ".engram" / "pi-agent"


def _is_mock_object(obj: Any) -> bool:
    return type(obj).__name__ in ("MagicMock", "NonCallableMagicMock")


def _read_stderr_safe(proc: Any) -> str:
    if proc.stderr is None:
        return ""
    try:
        read_fn = getattr(proc.stderr, "read", None)
        if callable(read_fn) and not _is_mock_object(proc.stderr):
            raw = read_fn()
            if isinstance(raw, (bytes, bytearray)):
                return raw.decode("utf-8", errors="replace").strip()
            return str(raw or "").strip()
        parts: list[str] = []
        for item in proc.stderr:
            if isinstance(item, (bytes, bytearray)):
                parts.append(item.decode("utf-8", errors="replace"))
            else:
                parts.append(str(item))
        return "".join(parts).strip()
    except Exception:
        return ""


def _terminate_proc(proc: Any) -> None:
    try:
        proc.terminate()
    except Exception:
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except Exception:
            pass
    except Exception:
        pass


@dataclass(frozen=True)
class PiRuntimeConfig:
    """Pi runtime 配置（决策 5：不定制 system prompt，靠 _build_prompt）。"""

    command: str = "pi"
    mode_args: tuple[str, ...] = ("--mode", "rpc", "--no-session")
    provider: str | None = None
    model: str | None = None
    thinking_level: str = "medium"
    extra_args: tuple[str, ...] = ()
    base_url: str | None = None
    api_key: str | None = None
    api: str = "openai-completions"
    is_custom_endpoint: bool = False
    managed_agent_dir: str | None = None


class PiRuntime:
    """Pi coding agent runtime via RPC mode (stdio JSON-RPC)."""

    def __init__(self, config: PiRuntimeConfig | None = None, sandbox_provider=None) -> None:
        self._config = config or PiRuntimeConfig()
        self._sandbox_provider = sandbox_provider

    def invoke(self, request: SpecialistRequest) -> SpecialistRawResult:
        start = time.time()
        crash_msg: str | None = None
        artifacts: tuple[Any, ...] = ()
        ws = get_subagent_workspace() or "/mnt/engram/user-data/workspace"
        before_files = self._snapshot_workspace_files(request.sandbox_id, ws)
        try:
            raw_output, usage = self._run_rpc_session(request)
            artifacts = self._collect_changed_artifacts(request.sandbox_id, ws, before_files)
        except subprocess.TimeoutExpired:
            raise SpecialistTimeoutError(
                timeout_seconds=request.timeout_seconds,
            )
        except FileNotFoundError:
            raise SpecialistStartupError(
                f"pi command not found: {self._config.command}. "
                "Install: npm install -g @earendil-works/pi-coding-agent"
            )
        except (SpecialistError, SubagentError):
            raise
        except Exception as e:
            crash_msg = redact_secrets(str(e))
        if crash_msg is not None:
            raise SpecialistCrashError(crash_msg)

        return SpecialistRawResult(
            raw_output=redact_secrets(raw_output),
            artifacts=artifacts,
            usage=usage,
            duration_seconds=time.time() - start,
        )

    def _run_rpc_session(
        self, request: SpecialistRequest
    ) -> tuple[str, TokenUsage | None]:
        """启动 pi --mode rpc 子进程，发 prompt，收 events，返 final text + usage。"""
        emitter = _progress_emitter_var.get()
        parent_cancel = _parent_cancel_var.get()
        subagent_cancel = get_cancel_event()
        parent_subagent_id = get_current_subagent_id()
        start = time.time()
        subagent_id = f"pi-{uuid.uuid4().hex[:8]}"

        def _emit(payload: dict[str, Any]) -> None:
            if emitter is None:
                return
            enriched = dict(payload)
            enriched.setdefault("specialist", "pi")
            if parent_subagent_id is not None:
                enriched.setdefault("parent_subagent_id", parent_subagent_id)
            try:
                emitter(enriched)
            except Exception:
                pass

        step_count = 0
        end_emitted = False

        def _emit_end(status: str, content: str) -> None:
            nonlocal end_emitted
            if end_emitted:
                return
            end_emitted = True
            safe_content = redact_secrets(content)
            _emit({
                "type": "subagent_end",
                "subagent_id": subagent_id,
                "goal": request.goal,
                "status": status,
                "step": step_count,
                "tool_name": "",
                "duration_seconds": round(time.time() - start, 3),
                "content": safe_content,
                "summary_preview": safe_content[:240],
            })

        timeout_s = float(request.timeout_seconds or 0)
        lock_deadline = (time.monotonic() + timeout_s) if timeout_s > 0 else None
        sandbox_lock = _get_sandbox_lock(request.sandbox_id)
        queued_emitted = False
        while True:
            if sandbox_lock.acquire(timeout=0.1):
                break
            if not queued_emitted:
                queued_emitted = True
                _emit({
                    "type": "subagent_progress",
                    "subagent_id": subagent_id,
                    "goal": request.goal,
                    "status": "queued",
                    "step": 0,
                    "tool_name": "waiting sandbox lock",
                    "duration_seconds": round(time.time() - start, 3),
                })
            if (parent_cancel is not None and parent_cancel.is_set()) or (
                subagent_cancel is not None and subagent_cancel.is_set()
            ):
                _emit_end("cancelled", "pi specialist cancelled while waiting for sandbox lock")
                raise SubagentCancelledError(
                    "pi specialist cancelled while waiting for sandbox lock"
                )
            if lock_deadline is not None and time.monotonic() >= lock_deadline:
                _emit_end("failed", f"specialist timeout ({request.timeout_seconds}s)")
                raise SpecialistTimeoutError(timeout_seconds=request.timeout_seconds)

        proc: subprocess.Popen[Any] | None = None
        try:
            cmd = self._build_command(request)
            env = self._build_env(request)
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
            assert proc.stdin is not None and proc.stdout is not None

            def _write_line(payload: dict[str, Any]) -> None:
                assert proc is not None and proc.stdin is not None
                stdin: Any = proc.stdin
                line_str = json.dumps(payload) + "\n"
                try:
                    stdin.write(line_str.encode("utf-8"))
                except TypeError:
                    stdin.write(line_str)
                stdin.flush()

            _emit({
                "type": "subagent_start",
                "subagent_id": subagent_id,
                "goal": request.goal,
                "status": "running",
                "step": 0,
                "tool_name": "",
                "duration_seconds": 0.0,
            })

            try:
                prompt = self._build_prompt(request)
                _write_line({"type": "prompt", "message": prompt, "id": "req-1"})

                line_queue: queue.Queue[str | None] = queue.Queue()

                def _read_stdout() -> None:
                    assert proc is not None and proc.stdout is not None
                    try:
                        readline = getattr(proc.stdout, "readline", None)
                        if callable(readline) and not _is_mock_object(proc.stdout):
                            while True:
                                raw = readline()
                                if not raw:
                                    break
                                if isinstance(raw, (bytes, bytearray)):
                                    line_queue.put(raw.decode("utf-8", errors="replace"))
                                else:
                                    line_queue.put(str(raw))
                        else:
                            for raw in proc.stdout:
                                if isinstance(raw, (bytes, bytearray)):
                                    line_queue.put(raw.decode("utf-8", errors="replace"))
                                else:
                                    line_queue.put(str(raw))
                    except Exception:
                        pass
                    finally:
                        line_queue.put(None)

                reader = threading.Thread(
                    target=_read_stdout,
                    daemon=True,
                    name=f"pi-stdout-{subagent_id}",
                )
                reader.start()

                deadline = (time.monotonic() + timeout_s) if timeout_s > 0 else None
                chunks: list[str] = []
                usage_data: dict[str, Any] = {}
                fallback_text = ""
                saw_agent_end = False
                settled_deadline: float | None = None

                while True:
                    if (parent_cancel is not None and parent_cancel.is_set()) or (
                        subagent_cancel is not None and subagent_cancel.is_set()
                    ):
                        try:
                            _write_line({"id": "abort-1", "type": "abort"})
                        except Exception:
                            pass
                        _terminate_proc(proc)
                        _emit_end("cancelled", "pi specialist cancelled by parent run")
                        raise SubagentCancelledError("pi specialist cancelled by parent run")

                    now = time.monotonic()
                    if deadline is not None and now >= deadline:
                        try:
                            _write_line({"id": "abort-1", "type": "abort"})
                        except Exception:
                            pass
                        _terminate_proc(proc)
                        _emit_end("failed", f"specialist timeout ({request.timeout_seconds}s)")
                        raise SpecialistTimeoutError(timeout_seconds=request.timeout_seconds)

                    if settled_deadline is not None and now >= settled_deadline:
                        break

                    poll_timeout = 0.1
                    if settled_deadline is not None:
                        poll_timeout = min(poll_timeout, max(0.01, settled_deadline - now))
                    elif deadline is not None:
                        poll_timeout = min(poll_timeout, max(0.01, deadline - now))

                    try:
                        line = line_queue.get(timeout=poll_timeout)
                    except queue.Empty:
                        continue

                    if line is None:
                        break

                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        event = json.loads(stripped)
                    except json.JSONDecodeError:
                        continue

                    etype = event.get("type")
                    if etype == "response":
                        if event.get("success") is False:
                            err_msg = str(event.get("error") or "pi rpc command failed")
                            _emit_end("failed", err_msg)
                            raise SpecialistCrashError(err_msg)

                    elif etype == "message_update":
                        ame = event.get("assistantMessageEvent", {})
                        if isinstance(ame, dict) and ame.get("type") == "text_delta":
                            delta = ame.get("delta")
                            if isinstance(delta, str):
                                chunks.append(delta)

                    elif etype == "tool_execution_start":
                        step_count += 1
                        tool_name = str(event.get("toolName") or event.get("tool_name") or "tool")
                        _emit({
                            "type": "subagent_progress",
                            "subagent_id": subagent_id,
                            "goal": request.goal,
                            "status": "running",
                            "step": step_count,
                            "tool_name": tool_name,
                            "duration_seconds": round(time.time() - start, 3),
                        })

                    elif etype == "agent_end":
                        msgs = event.get("messages", [])
                        for msg in reversed(msgs):
                            if isinstance(msg, dict) and msg.get("role") == "assistant":
                                usage_data = msg.get("usage", {}) or {}
                                fallback_text = self._extract_message_text(msg)
                                break
                        saw_agent_end = True
                        settled_deadline = time.monotonic() + 0.3

                    elif etype == "agent_settled":
                        break

                    elif etype == "extension_error":
                        err_msg = f"pi extension error: {event.get('error', 'unknown')}"
                        _emit_end("failed", err_msg)
                        raise SpecialistCrashError(err_msg)

                raw_output = "".join(chunks) or fallback_text
                if not saw_agent_end and not raw_output:
                    rc = proc.poll()
                    if isinstance(rc, int) and rc != 0:
                        stderr_text = _read_stderr_safe(proc)
                        if stderr_text:
                            err_msg = redact_secrets(
                                f"pi exited with code {rc}: {stderr_text[:500]}"
                            )
                            _emit_end("failed", err_msg)
                            raise SpecialistCrashError(err_msg, exit_code=rc)

                usage = self._extract_usage(usage_data)
                _emit_end("completed", raw_output)
                return raw_output, usage

            except (SpecialistError, SubagentError):
                raise
            except Exception as exc:
                _emit_end("failed", str(exc))
                raise
            finally:
                if proc.stdin is not None:
                    try:
                        proc.stdin.close()
                    except Exception:
                        pass
                _terminate_proc(proc)
        finally:
            sandbox_lock.release()

    def _extract_message_text(self, msg: dict[str, Any]) -> str:
        content = msg.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: list[str] = []
            for block in content:
                if isinstance(block, str):
                    parts.append(block)
                elif isinstance(block, dict) and block.get("type") == "text":
                    text = block.get("text")
                    if isinstance(text, str):
                        parts.append(text)
            return "".join(parts)
        return ""

    def _build_command(self, request: SpecialistRequest) -> list[str]:
        """组装 pi CLI 命令（Windows `.cmd`/`.ps1` 适配 + 严格沙箱隔离参数）。"""
        exe = resolve_executable(self._config.command) or self._config.command
        if exe.lower().endswith(".ps1"):
            cmd = [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                exe,
            ]
        else:
            cmd = [exe]

        cmd.extend(self._config.mode_args)

        # pi 1.5.2 约束：--provider 必须与 --model 成对传递
        if self._config.provider and self._config.model:
            cmd.extend(["--provider", self._config.provider, "--model", self._config.model])
        elif self._config.model:
            cmd.extend(["--model", self._config.model])

        if self._config.thinking_level:
            cmd.extend(["--thinking", self._config.thinking_level])

        # 决策 1：禁用 pi 自带工具与扩展，仅加载 Engram sandbox bridge extension
        cmd.extend([
            "--no-builtin-tools",
            "--no-extensions",
            "--no-skills",
            "--no-context-files",
            "--no-mcp",
            "-e",
            str(self._engram_extension_path()),
        ])
        # 决策 5：不传 --system-prompt（MVP 靠 _build_prompt 在 user message 塞 context）
        cmd.extend(self._config.extra_args)
        return cmd

    def _ensure_managed_models_json(self) -> Path | None:
        """为自定义/OpenAI 兼容端点生成受管 models.json（INV#8：零明文 API key 落盘）。"""
        if not (
            self._config.is_custom_endpoint
            and self._config.base_url
            and self._config.model
        ):
            return None

        agent_dir = (
            Path(self._config.managed_agent_dir)
            if self._config.managed_agent_dir
            else _default_managed_agent_dir()
        )
        agent_dir.mkdir(parents=True, exist_ok=True)
        models_path = agent_dir / "models.json"

        data: dict[str, Any] = {}
        if models_path.is_file():
            try:
                loaded = json.loads(models_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except Exception:
                data = {}

        providers = data.get("providers")
        if not isinstance(providers, dict):
            providers = {}

        providers["engram-custom"] = {
            "baseUrl": self._config.base_url,
            "apiKey": "$ENGRAM_PI_RESOLVED_API_KEY",
            "api": self._config.api or "openai-completions",
            "authHeader": True,
            "models": [
                {
                    "id": self._config.model,
                    "name": self._config.model,
                    "cost": {
                        "input": 0,
                        "output": 0,
                        "cacheRead": 0,
                        "cacheWrite": 0,
                    },
                    "contextWindow": 128000,
                    "maxTokens": 16384,
                }
            ],
        }
        data["providers"] = providers
        models_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        return agent_dir

    def _build_env(self, request: SpecialistRequest) -> dict[str, str] | None:
        """透传凭证 env vars + 受管 models.json + Engram sandbox MCP endpoint。"""
        auth_env: dict[str, str] = {}
        for var in _PROVIDER_ENV_VARS.values():
            val = os.getenv(var)
            if val:
                auth_env[var] = val

        # PI_CODING_AGENT_DIR（自定义配置目录）
        pi_dir = os.getenv("PI_CODING_AGENT_DIR")
        if pi_dir:
            auth_env["PI_CODING_AGENT_DIR"] = pi_dir

        if self._config.api_key:
            auth_env["ENGRAM_PI_RESOLVED_API_KEY"] = self._config.api_key
            if self._config.provider:
                mapped_var = _PROVIDER_ENV_VARS.get(self._config.provider)
                if mapped_var and mapped_var not in auth_env:
                    auth_env[mapped_var] = self._config.api_key

        agent_dir = self._ensure_managed_models_json()
        if agent_dir is not None:
            auth_env["PI_CODING_AGENT_DIR"] = str(agent_dir)

        # 决策 1：传 Engram SpecialistMcpServer HTTP Bridge（优先）+ stdio 命令（回退）
        if request.sandbox_id:
            cmd_parts = self._resolve_mcp_command_parts(request.sandbox_id)
            auth_env["ENGRAM_SANDBOX_MCP_CMD_JSON"] = json.dumps(cmd_parts)
            auth_env["ENGRAM_SANDBOX_MCP_ENDPOINT"] = " ".join(cmd_parts)
            auth_env["ENGRAM_SANDBOX_ID"] = request.sandbox_id
            ws = get_subagent_workspace()
            if ws:
                auth_env["ENGRAM_SANDBOX_WRITE_ROOT"] = ws
            if (
                self._sandbox_provider is not None
                and not _is_mock_object(self._sandbox_provider)
                and hasattr(self._sandbox_provider, "get")
            ):
                try:
                    from engram.backend.agents.multiagent.mcp.http_mcp_bridge import (
                        get_http_mcp_bridge,
                    )

                    bridge = get_http_mcp_bridge(self._sandbox_provider)
                    if bridge is not None:
                        auth_env["ENGRAM_SANDBOX_MCP_HTTP_URL"] = bridge.url
                        auth_env["ENGRAM_SANDBOX_MCP_TOKEN"] = bridge.token
                except Exception:
                    logger.debug("Failed to initialize HTTP MCP bridge; using stdio fallback", exc_info=True)

        if not auth_env:
            return None
        # merge：父进程 env + auth vars 覆盖（保证 PATH/HOME 等基础 env 可用）
        return {**os.environ, **auth_env}

    def _build_prompt(self, request: SpecialistRequest) -> str:
        """构造给 pi 的 prompt（决策 5：MVP 不定制 system prompt）。"""
        parts = [request.goal]
        if request.context_summary:
            parts.append(f"\n\n## Context\n{request.context_summary}")
        if request.success_criteria:
            parts.append(f"\n\n## Success Criteria\n{request.success_criteria}")
        parts.append(
            "\n\n## Output Format\n"
            "After completing the task, summarize in three sections:\n"
            "## What You Did\n"
            "- Files changed (paths + brief description)\n"
            "- Commands run\n"
            "## Success\n"
            "- Whether success criteria are met (yes/no/partial)\n"
            "- Evidence (test results, file existence, etc.)\n"
            "## Gaps\n"
            "- Any incomplete parts or blockers\n"
            "- Next steps if incomplete"
        )
        ws = get_subagent_workspace()
        if ws:
            parts.append(
                f"\n\n## Workspace Rule\n"
                f"Write all new or modified files strictly inside `{ws}/`.\n"
                "You may read shared files, but do not overwrite workspace root "
                "or sibling `sub-*` directories."
            )
        return "".join(parts)

    def _extract_usage(
        self, usage_data: dict[str, Any]
    ) -> TokenUsage | None:
        """从 pi agent_end 事件的 usage 字段提取 TokenUsage。"""
        if not usage_data:
            return None
        try:
            tokens = usage_data.get("tokens")
            if isinstance(tokens, dict) and tokens:
                return TokenUsage(
                    prompt_tokens=int(tokens.get("input", 0)),
                    completion_tokens=int(tokens.get("output", 0)),
                    total_tokens=int(tokens.get("total", 0)),
                )
            if any(
                k in usage_data
                for k in ("input", "input_tokens", "prompt_tokens", "output", "output_tokens", "completion_tokens", "total", "totalTokens", "total_tokens")
            ):
                inp = int(
                    usage_data.get("input")
                    or usage_data.get("input_tokens")
                    or usage_data.get("prompt_tokens")
                    or 0
                )
                out = int(
                    usage_data.get("output")
                    or usage_data.get("output_tokens")
                    or usage_data.get("completion_tokens")
                    or 0
                )
                tot = int(
                    usage_data.get("total")
                    or usage_data.get("totalTokens")
                    or usage_data.get("total_tokens")
                    or (inp + out)
                )
                return TokenUsage(
                    prompt_tokens=inp,
                    completion_tokens=out,
                    total_tokens=tot,
                )
            return None
        except (TypeError, ValueError):
            return None

    def _resolve_mcp_command_parts(self, sandbox_id: str) -> list[str]:
        """解析 Engram SpecialistMcpServer 启动命令参数列表（使用 sys.executable）。"""
        parts = [
            sys.executable,
            "-m",
            "engram.backend.agents.multiagent.mcp.specialist_mcp_server",
            "--sandbox-id",
            sandbox_id,
        ]
        append_sandbox_url_args(parts, self._sandbox_provider, sandbox_id)
        ws = get_subagent_workspace()
        if ws:
            parts.extend(["--write-root", ws])
        return parts

    def _resolve_mcp_endpoint(self, sandbox_id: str) -> str:
        """解析 Engram SpecialistMcpServer endpoint 字符串。"""
        return " ".join(self._resolve_mcp_command_parts(sandbox_id))

    def _snapshot_workspace_files(
        self, sandbox_id: str | None, workspace_dir: str
    ) -> dict[str, int]:
        if not sandbox_id or self._sandbox_provider is None or _is_mock_object(self._sandbox_provider):
            return {}
        try:
            sb = self._sandbox_provider.get(sandbox_id)
            if sb is None:
                return {}
            host_path = sb.get_host_path(workspace_dir)
            if not isinstance(host_path, str) or not host_path:
                return {}
            root = Path(host_path)
            if not root.exists():
                return {}
            snap: dict[str, int] = {}
            for p in root.rglob("*"):
                if p.is_file():
                    rel = p.relative_to(root).as_posix()
                    snap[f"{workspace_dir.rstrip('/')}/{rel}"] = p.stat().st_mtime_ns
            return snap
        except Exception:
            return {}

    def _collect_changed_artifacts(
        self, sandbox_id: str | None, workspace_dir: str, before: dict[str, int]
    ) -> tuple[Any, ...]:
        from engram.backend.agents.multiagent.types import ArtifactRef

        after = self._snapshot_workspace_files(sandbox_id, workspace_dir)
        return tuple(
            ArtifactRef(path=path, artifact_type="file", specialist_name="pi")
            for path, mtime in sorted(after.items())
            if before.get(path) != mtime
        )

    def _engram_extension_path(self) -> str:
        """Engram sandbox bridge extension 路径（随 Engram 安装）。"""
        import pathlib

        from engram.backend.agents.multiagent import __path__ as pkg_path

        return str(
            pathlib.Path(pkg_path[0])
            / "extensions"
            / "pi-sandbox-bridge"
            / "index.ts"
        )
