"""PiRuntime 单测 — RPC 协议 + extension 加载 + env 透传 + prompt 构造（P1）。

验证（tasks.md 1.2）：
- test_invoke_success: mock subprocess，验证 prompt 发送 + events 解析 + final text + usage 提取
- test_build_command: 验证 --no-builtin-tools + -e engram-sandbox-bridge 加载（决策 1）
- test_build_env: 验证凭证 env 透传（国内优先）+ ENGRAM_SANDBOX_MCP_ENDPOINT（决策 1 + 决策 3）
- test_build_prompt: 验证三段输出格式（决策 5）
- test_pi_not_found: pi 命令不在 PATH，抛 SpecialistStartupError
- test_extension_error: extension_error 事件抛 SpecialistCrashError
- test_timeout: 超时抛 SpecialistTimeoutError
"""
from __future__ import annotations

import json
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from engram.backend.agents.multiagent.exceptions import (
    SpecialistCrashError,
    SpecialistStartupError,
    SpecialistTimeoutError,
)
from engram.backend.agents.multiagent.runtimes.pi_runtime import (
    PiRuntime,
    PiRuntimeConfig,
)
from engram.backend.agents.multiagent.types import SpecialistRequest


def _make_request(**kwargs) -> SpecialistRequest:
    defaults = dict(
        goal="write a function",
        success_criteria="function exists and passes tests",
        context_summary="python project",
        sandbox_id="sb123abc",
        artifacts_path="/workspace",
        timeout_seconds=60,
    )
    defaults.update(kwargs)
    return SpecialistRequest(**defaults)


def _make_event_line(event_dict: dict) -> str:
    """构造 pi RPC stdout 一行 JSON 事件。"""
    return json.dumps(event_dict)


def _mock_proc(stdout_lines: list[str], returncode: int = 0):
    """构造 mock subprocess.Popen，stdout 返指定 lines。"""
    mock_proc = MagicMock()
    mock_proc.stdout = iter(stdout_lines)
    mock_proc.stderr = iter([])
    mock_proc.stdin = MagicMock()
    mock_proc.wait.return_value = returncode
    mock_proc.terminate.return_value = None
    mock_proc.kill.return_value = None
    return mock_proc


# ---------------------------------------------------------------------------
# _build_command（决策 1：--no-builtin-tools + -e engram-sandbox-bridge）
# ---------------------------------------------------------------------------


def test_build_command_no_builtin_tools():
    """决策 1：命令含 --no-builtin-tools，pi 不能用自带 read/write/edit/bash。"""
    rt = PiRuntime()
    cmd = rt._build_command(_make_request())
    assert "--no-builtin-tools" in cmd


def test_build_command_loads_sandbox_bridge_extension():
    """决策 1：命令含 -e <engram_extension_path>，加载 engram-sandbox-bridge。"""
    rt = PiRuntime()
    cmd = rt._build_command(_make_request())
    assert "-e" in cmd
    # extension 路径含 pi-sandbox-bridge
    e_idx = cmd.index("-e")
    assert e_idx + 1 < len(cmd)
    assert "pi-sandbox-bridge" in cmd[e_idx + 1]
    assert cmd[e_idx + 1].endswith("index.ts")


def test_build_command_with_provider_and_model():
    """config 配 provider + model 时命令含 --provider + --model。"""
    rt = PiRuntime(
        PiRuntimeConfig(provider="deepseek", model="deepseek-chat")
    )
    cmd = rt._build_command(_make_request())
    assert "--provider" in cmd
    assert "deepseek" in cmd
    assert "--model" in cmd
    assert "deepseek-chat" in cmd


def test_build_command_with_thinking_level():
    """config 配 thinking_level 时命令含 --thinking。"""
    rt = PiRuntime(PiRuntimeConfig(thinking_level="high"))
    cmd = rt._build_command(_make_request())
    assert "--thinking" in cmd
    assert "high" in cmd


def test_build_command_no_system_prompt_flag():
    """决策 5：不传 --system-prompt / --append-system-prompt。"""
    rt = PiRuntime()
    cmd = rt._build_command(_make_request())
    assert "--system-prompt" not in cmd
    assert "--append-system-prompt" not in cmd


def test_build_command_default_mode_args():
    """默认 mode_args 含 --mode rpc --no-session。"""
    rt = PiRuntime()
    cmd = rt._build_command(_make_request())
    assert "--mode" in cmd
    assert "rpc" in cmd
    assert "--no-session" in cmd


# ---------------------------------------------------------------------------
# _build_env（决策 1：ENGRAM_SANDBOX_MCP_ENDPOINT + 决策 3：国内 provider 优先）
# ---------------------------------------------------------------------------


def test_build_env_transmits_deepseek_key(monkeypatch):
    """决策 3：DEEPSEEK_API_KEY 透传（国内 provider 优先）。"""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-deepseek")
    monkeypatch.delenv("KIMI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    rt = PiRuntime()
    env = rt._build_env(_make_request(sandbox_id="sb123"))
    assert env is not None
    assert env["DEEPSEEK_API_KEY"] == "sk-deepseek"


def test_build_env_transmits_anthropic_key(monkeypatch):
    """ANTHROPIC_API_KEY 透传。"""
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant")
    rt = PiRuntime()
    env = rt._build_env(_make_request(sandbox_id="sb123"))
    assert env is not None
    assert env["ANTHROPIC_API_KEY"] == "sk-ant"


def test_build_env_passes_sandbox_mcp_endpoint(monkeypatch):
    """决策 1：request.sandbox_id 非空时 env 含 ENGRAM_SANDBOX_MCP_ENDPOINT。"""
    for var in ("DEEPSEEK_API_KEY", "ANTHROPIC_API_KEY", "KIMI_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant")  # 设一个 auth var 触发 merge
    rt = PiRuntime()
    env = rt._build_env(_make_request(sandbox_id="sb123abc"))
    assert env is not None
    assert "ENGRAM_SANDBOX_MCP_ENDPOINT" in env
    assert "sb123abc" in env["ENGRAM_SANDBOX_MCP_ENDPOINT"]


def test_build_env_no_sandbox_id_no_endpoint(monkeypatch):
    """request.sandbox_id=None 时 env 不含 ENGRAM_SANDBOX_MCP_ENDPOINT。"""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant")
    rt = PiRuntime()
    env = rt._build_env(_make_request(sandbox_id=None))
    assert env is not None
    assert "ENGRAM_SANDBOX_MCP_ENDPOINT" not in env


def test_build_env_no_auth_vars_no_sandbox_returns_none(monkeypatch):
    """无 auth env vars + 无 sandbox_id 时返 None。"""
    for var in (
        "DEEPSEEK_API_KEY", "ANTHROPIC_API_KEY", "KIMI_API_KEY",
        "OPENAI_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY",
        "GROQ_API_KEY", "XAI_API_KEY", "MISTRAL_API_KEY", "TOGETHER_API_KEY",
        "MINIMAX_API_KEY", "XIAOMI_API_KEY", "ZAI_API_KEY",
        "PI_CODING_AGENT_DIR",
    ):
        monkeypatch.delenv(var, raising=False)
    rt = PiRuntime()
    env = rt._build_env(_make_request(sandbox_id=None))
    assert env is None


def test_build_env_merges_parent_env(monkeypatch):
    """_build_env 返 merge 后的 env（父 env + auth vars 覆盖）。"""
    import os
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant")
    parent_path = os.environ.get("PATH", "")
    rt = PiRuntime()
    env = rt._build_env(_make_request(sandbox_id="sb1"))
    assert env is not None
    assert env["PATH"] == parent_path
    assert env["ANTHROPIC_API_KEY"] == "sk-ant"


def test_build_env_passes_pi_coding_agent_dir(monkeypatch):
    """PI_CODING_AGENT_DIR 透传（自定义配置目录）。"""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant")  # 触发 merge
    monkeypatch.setenv("PI_CODING_AGENT_DIR", "/custom/pi/dir")
    rt = PiRuntime()
    env = rt._build_env(_make_request(sandbox_id="sb1"))
    assert env is not None
    assert env["PI_CODING_AGENT_DIR"] == "/custom/pi/dir"


# ---------------------------------------------------------------------------
# _build_prompt（决策 5：MVP 不定制 system prompt，靠 user message 塞 context）
# ---------------------------------------------------------------------------


def test_build_prompt_contains_goal():
    """prompt 含 goal。"""
    rt = PiRuntime()
    prompt = rt._build_prompt(_make_request(goal="write auth.py"))
    assert "write auth.py" in prompt


def test_build_prompt_contains_context_summary():
    """prompt 含 context_summary。"""
    rt = PiRuntime()
    prompt = rt._build_prompt(_make_request(context_summary="existing code here"))
    assert "## Context" in prompt
    assert "existing code here" in prompt


def test_build_prompt_contains_success_criteria():
    """prompt 含 success_criteria。"""
    rt = PiRuntime()
    prompt = rt._build_prompt(
        _make_request(success_criteria="tests pass + no breaking changes")
    )
    assert "## Success Criteria" in prompt
    assert "tests pass + no breaking changes" in prompt


def test_build_prompt_contains_three_section_output_format():
    """决策 5：prompt 含三段输出格式（What You Did / Success / Gaps）。"""
    rt = PiRuntime()
    prompt = rt._build_prompt(_make_request())
    assert "## Output Format" in prompt
    assert "## What You Did" in prompt
    assert "## Success" in prompt
    assert "## Gaps" in prompt


# ---------------------------------------------------------------------------
# invoke（RPC 协议 + events 解析 + 异常处理）
# ---------------------------------------------------------------------------


def test_invoke_success_via_mock(monkeypatch):
    """mock subprocess，验证 prompt 发送 + events 解析 + final text + usage 提取。"""
    rt = PiRuntime()
    # 模拟 pi RPC stdout 事件流
    stdout_lines = [
        _make_event_line({"type": "agent_start"}),
        _make_event_line({
            "type": "message_update",
            "assistantMessageEvent": {"type": "text_delta", "delta": "Hello "},
        }),
        _make_event_line({
            "type": "message_update",
            "assistantMessageEvent": {"type": "text_delta", "delta": "world"},
        }),
        _make_event_line({
            "type": "agent_end",
            "messages": [
                {
                    "role": "assistant",
                    "usage": {
                        "tokens": {
                            "input": 100,
                            "output": 50,
                            "total": 150,
                        }
                    },
                }
            ],
        }),
    ]
    mock_proc = _mock_proc(stdout_lines)
    with patch("subprocess.Popen", return_value=mock_proc):
        result = rt.invoke(_make_request())

    assert result.raw_output == "Hello world"
    assert result.usage is not None
    assert result.usage.prompt_tokens == 100
    assert result.usage.completion_tokens == 50
    assert result.usage.total_tokens == 150
    assert result.duration_seconds >= 0


def test_invoke_no_usage_returns_none(monkeypatch):
    """agent_end 事件无 usage 字段时 TokenUsage=None。"""
    rt = PiRuntime()
    stdout_lines = [
        _make_event_line({"type": "agent_start"}),
        _make_event_line({
            "type": "message_update",
            "assistantMessageEvent": {"type": "text_delta", "delta": "ok"},
        }),
        _make_event_line({"type": "agent_end", "messages": []}),
    ]
    mock_proc = _mock_proc(stdout_lines)
    with patch("subprocess.Popen", return_value=mock_proc):
        result = rt.invoke(_make_request())

    assert result.raw_output == "ok"
    assert result.usage is None


def test_invoke_extension_error_raises_crash():
    """extension_error 事件抛 SpecialistCrashError。"""
    rt = PiRuntime()
    stdout_lines = [
        _make_event_line({
            "type": "extension_error",
            "error": "extension failed to load",
        }),
    ]
    mock_proc = _mock_proc(stdout_lines)
    with patch("subprocess.Popen", return_value=mock_proc):
        with pytest.raises(SpecialistCrashError, match="extension error"):
            rt.invoke(_make_request())


def test_invoke_pi_not_found_raises_startup():
    """pi 命令不在 PATH（Popen 抛 FileNotFoundError）→ SpecialistStartupError。"""
    rt = PiRuntime()
    with patch("subprocess.Popen", side_effect=FileNotFoundError("pi not found")):
        with pytest.raises(SpecialistStartupError, match="pi command not found"):
            rt.invoke(_make_request())


def test_invoke_timeout_raises_timeout():
    """pi 子进程超时 → SpecialistTimeoutError。"""
    rt = PiRuntime()

    def _mock_popen(*args, **kwargs):
        mock_proc = MagicMock()
        mock_proc.stdout = iter([])  # 无输出，模拟卡住
        mock_proc.stdin = MagicMock()
        # stdin.flush 会抛 BrokenPipeError，但这里模拟 wait 超时
        mock_proc.stdin.close = MagicMock()
        mock_proc.wait.side_effect = subprocess.TimeoutExpired(cmd="pi", timeout=5)
        mock_proc.terminate.return_value = None
        mock_proc.kill.return_value = None
        # stdout 迭代完无 agent_end，_run_rpc_session 返空，但 invoke 不会超时
        # 这里用 side_effect 让 Popen 抛 TimeoutExpired
        raise subprocess.TimeoutExpired(cmd="pi", timeout=5)

    with patch("subprocess.Popen", side_effect=_mock_popen):
        with pytest.raises(SpecialistTimeoutError):
            rt.invoke(_make_request(timeout_seconds=5))


def test_invoke_skips_invalid_json_lines():
    """stdout 含无效 JSON 行时跳过，不崩。"""
    rt = PiRuntime()
    stdout_lines = [
        "invalid json line\n",
        _make_event_line({"type": "agent_start"}),
        "another invalid\n",
        _make_event_line({
            "type": "message_update",
            "assistantMessageEvent": {"type": "text_delta", "delta": "ok"},
        }),
        _make_event_line({"type": "agent_end", "messages": []}),
    ]
    mock_proc = _mock_proc(stdout_lines)
    with patch("subprocess.Popen", return_value=mock_proc):
        result = rt.invoke(_make_request())

    assert result.raw_output == "ok"


def test_invoke_skips_empty_lines():
    """stdout 含空行时跳过。"""
    rt = PiRuntime()
    stdout_lines = [
        "\n",
        "  \n",
        _make_event_line({
            "type": "message_update",
            "assistantMessageEvent": {"type": "text_delta", "delta": "text"},
        }),
        _make_event_line({"type": "agent_end", "messages": []}),
    ]
    mock_proc = _mock_proc(stdout_lines)
    with patch("subprocess.Popen", return_value=mock_proc):
        result = rt.invoke(_make_request())

    assert result.raw_output == "text"


# ---------------------------------------------------------------------------
# custom config
# ---------------------------------------------------------------------------


def test_custom_command():
    """自定义 command（如 /usr/local/bin/pi）。"""
    rt = PiRuntime(PiRuntimeConfig(command="/usr/local/bin/pi"))
    assert rt._config.command == "/usr/local/bin/pi"


def test_custom_extra_args():
    """自定义 extra_args。"""
    rt = PiRuntime(PiRuntimeConfig(extra_args=("--verbose",)))
    cmd = rt._build_command(_make_request())
    assert "--verbose" in cmd


# ---------------------------------------------------------------------------
# Phase 3 Workstream D: Windows .ps1/.cmd, isolation, models.json, binary JSONL, progress & cancel
# ---------------------------------------------------------------------------


def test_build_command_windows_cmd_and_ps1_wrapping(monkeypatch):
    monkeypatch.setattr(
        "engram.backend.agents.multiagent.runtimes.pi_runtime.resolve_executable",
        lambda name: "C:\\npm\\pi.cmd",
    )
    rt = PiRuntime()
    cmd = rt._build_command(_make_request())
    assert cmd[0] == "C:\\npm\\pi.cmd"

    monkeypatch.setattr(
        "engram.backend.agents.multiagent.runtimes.pi_runtime.resolve_executable",
        lambda name: "C:\\npm\\pi.ps1",
    )
    cmd_ps1 = rt._build_command(_make_request())
    assert cmd_ps1[:6] == [
        "powershell",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        "C:\\npm\\pi.ps1",
    ]


def test_build_command_strict_isolation_and_provider_model_pairing():
    rt_pair = PiRuntime(PiRuntimeConfig(provider="deepseek", model="deepseek-chat"))
    cmd_pair = rt_pair._build_command(_make_request())
    for flag in (
        "--no-builtin-tools",
        "--no-extensions",
        "--no-skills",
        "--no-context-files",
        "--no-mcp",
    ):
        assert flag in cmd_pair
    assert "--provider" in cmd_pair
    assert "--model" in cmd_pair

    # pi 1.5.2 约束：无 model 时不得单独传 --provider
    rt_no_model = PiRuntime(PiRuntimeConfig(provider="deepseek", model=None))
    cmd_no_model = rt_no_model._build_command(_make_request())
    assert "--provider" not in cmd_no_model


def test_managed_models_json_has_zero_plaintext_api_keys(tmp_path, monkeypatch):
    agent_dir = tmp_path / "pi-agent"
    secret = "sk-super-secret-plaintext-12345"
    rt = PiRuntime(
        PiRuntimeConfig(
            provider="engram-custom",
            model="qwen3-coder",
            base_url="https://relay.example.com/v1",
            api_key=secret,
            is_custom_endpoint=True,
            managed_agent_dir=str(agent_dir),
        )
    )
    env = rt._build_env(_make_request(sandbox_id="sb-custom"))
    assert env is not None
    assert env["ENGRAM_PI_RESOLVED_API_KEY"] == secret
    assert env["PI_CODING_AGENT_DIR"] == str(agent_dir)
    assert "ENGRAM_SANDBOX_MCP_CMD_JSON" in env
    assert "ENGRAM_SANDBOX_MCP_ENDPOINT" in env

    cmd_json = json.loads(env["ENGRAM_SANDBOX_MCP_CMD_JSON"])
    assert "engram.backend.agents.multiagent.mcp.specialist_mcp_server" in cmd_json
    assert "--sandbox-id" in cmd_json

    models_file = agent_dir / "models.json"
    assert models_file.exists()
    raw_text = models_file.read_text(encoding="utf-8")
    assert secret not in raw_text
    parsed = json.loads(raw_text)
    custom_cfg = parsed["providers"]["engram-custom"]
    assert custom_cfg["baseUrl"] == "https://relay.example.com/v1"
    assert custom_cfg["apiKey"] == "$ENGRAM_PI_RESOLVED_API_KEY"
    assert custom_cfg["models"][0]["id"] == "qwen3-coder"


def test_invoke_binary_utf8_jsonl_and_agent_settled():
    import io

    rt = PiRuntime()
    events = [
        _make_event_line({"type": "agent_start"}),
        _make_event_line({
            "type": "message_update",
            "assistantMessageEvent": {"type": "text_delta", "delta": "完成："},
        }),
        _make_event_line({
            "type": "message_update",
            "assistantMessageEvent": {"type": "text_delta", "delta": "中文UTF-8"},
        }),
        _make_event_line({"type": "agent_end", "messages": []}),
        _make_event_line({"type": "agent_settled"}),
    ]
    stdout_bytes = ("\n".join(events) + "\n").encode("utf-8")

    written_chunks: list[bytes] = []

    class _StdinCapture:
        def write(self, data: bytes) -> int:
            written_chunks.append(data)
            return len(data)

        def flush(self) -> None:
            pass

        def close(self) -> None:
            pass

    proc = MagicMock()
    proc.stdout = io.BytesIO(stdout_bytes)
    proc.stderr = io.BytesIO(b"")
    proc.stdin = _StdinCapture()
    proc.poll.return_value = 0
    proc.wait.return_value = 0

    with patch("subprocess.Popen", return_value=proc):
        result = rt.invoke(_make_request())

    assert result.raw_output == "完成：中文UTF-8"
    assert b'"type": "prompt"' in b"".join(written_chunks)


def test_invoke_response_error_raises_crash():
    rt = PiRuntime()
    stdout_lines = [
        _make_event_line({
            "type": "response",
            "id": "req-1",
            "success": False,
            "error": "invalid model selected",
        })
    ]
    mock_proc = _mock_proc(stdout_lines)
    with patch("subprocess.Popen", return_value=mock_proc):
        with pytest.raises(SpecialistCrashError, match="invalid model selected"):
            rt.invoke(_make_request())


def test_invoke_emits_progress_and_start_end_events():
    from engram.backend.agents.multiagent.runtimes.subagent_runtime import (
        subagent_execution_context,
    )

    rt = PiRuntime()
    stdout_lines = [
        _make_event_line({"type": "tool_execution_start", "toolName": "engram_read_file"}),
        _make_event_line({
            "type": "message_update",
            "assistantMessageEvent": {"type": "text_delta", "delta": "done"},
        }),
        _make_event_line({"type": "agent_end", "messages": []}),
    ]
    mock_proc = _mock_proc(stdout_lines)
    emitted: list[dict] = []

    with subagent_execution_context(emit_progress=emitted.append):
        with patch("subprocess.Popen", return_value=mock_proc):
            res = rt.invoke(_make_request(goal="fix bug"))

    assert res.raw_output == "done"
    types = [e["type"] for e in emitted]
    assert types[0] == "subagent_start"
    assert "subagent_progress" in types
    assert types[-1] == "subagent_end"
    progress_ev = next(e for e in emitted if e["type"] == "subagent_progress")
    assert progress_ev["tool_name"] == "engram_read_file"
    assert progress_ev["step"] == 1
    assert emitted[-1]["status"] == "completed"


def test_invoke_parent_cancel_sends_abort_and_raises_cancelled():
    import threading
    from engram.backend.agents.multiagent.exceptions import SubagentCancelledError
    from engram.backend.agents.multiagent.runtimes.subagent_runtime import (
        subagent_execution_context,
    )

    rt = PiRuntime()
    cancel_ev = threading.Event()
    cancel_ev.set()
    emitted: list[dict] = []

    proc = MagicMock()
    proc.stdout = iter([])
    proc.stderr = iter([])
    proc.stdin = MagicMock()
    proc.poll.return_value = None
    proc.wait.return_value = 0

    with subagent_execution_context(cancel_event=cancel_ev, emit_progress=emitted.append):
        with patch("subprocess.Popen", return_value=proc):
            with pytest.raises(SubagentCancelledError):
                rt.invoke(_make_request(goal="cancelled task"))

    assert any(
        e.get("type") == "subagent_end" and e.get("status") == "cancelled"
        for e in emitted
    )
    written_calls = [str(c) for c in proc.stdin.write.call_args_list]
    assert any("abort" in c for c in written_calls)
