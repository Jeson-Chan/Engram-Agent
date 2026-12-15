"""Phase 3A 阻断性安全门禁测试 — Multiagent 递归深度硬门禁、超时收敛与凭据脱敏隔离。

覆盖 spec.md 场景 6–7（全部确定性执行，0 skipped）：
6. Leaf 子代理无法递归派生（`max_spawn_depth=1` 硬门禁）、并发子代理超时收敛、
   以及 `SandboxBinder` 共享 thread sandbox 绑定一致性与异常/超时清理
7. 子代理/specialist 异常文本、原始输出、`ResultSummarizer` 摘要、`ArtifactRef`、
   `OrchestrationMiddleware` 工具错误消息与 `MultiAgentMetricsStore` 持久化日志零凭据明文泄漏
"""
from __future__ import annotations

import concurrent.futures
import json
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from engram.backend.agents.multiagent.eval.types import DecisionLogRecord
from engram.backend.agents.multiagent.exceptions import (
    SpecialistCrashError,
    SubagentSpawnDepthError,
    SubagentTimeoutError,
)
from engram.backend.agents.multiagent.metrics import (
    InMemoryMultiAgentMetricsStore,
    MultiAgentMetricsStore,
)
from engram.backend.agents.multiagent.middleware import OrchestrationMiddleware
from engram.backend.agents.multiagent.redaction import REDACTED, redact_secrets
from engram.backend.agents.multiagent.runtimes.claude_code_runtime import (
    ClaudeCodeRuntime,
)
from engram.backend.agents.multiagent.runtimes.codex_runtime import CodexRuntime
from engram.backend.agents.multiagent.runtimes.pi_runtime import PiRuntime
from engram.backend.agents.multiagent.runtimes.subagent_runtime import (
    MAX_SPAWN_DEPTH,
    SubagentRuntime,
    get_spawn_depth,
)
from engram.backend.agents.multiagent.sandbox_binder import PerSubagentBinder
from engram.backend.agents.multiagent.summarizers.result.pi_result_summarizer import (
    PiResultSummarizer,
)
from engram.backend.agents.multiagent.summarizers.result.self_copy_result_summarizer import (
    SelfCopyResultSummarizer,
)
from engram.backend.agents.multiagent.tools import (
    make_specialist_tool,
    make_subagent_tool,
)
from engram.backend.agents.multiagent.types import (
    ArtifactRef,
    SpecialistRawResult,
    SpecialistRequest,
    SubagentRequest,
)
from engram.backend.agents.sandbox.integration.context import (
    get_sandbox_id,
    set_sandbox_id,
)
from engram.backend.agents.sandbox.local.local_sandbox_provider import (
    LocalSandboxProvider,
)


def _make_specialist_request(**overrides) -> SpecialistRequest:
    defaults = {
        "goal": "analyze module",
        "success_criteria": "produce summary",
        "context_summary": "ctx",
        "sandbox_id": "sb-thread-shared",
        "artifacts_path": "/mnt/engram/user-data/workspace",
        "max_steps": 5,
        "timeout_seconds": 10,
    }
    defaults.update(overrides)
    return SpecialistRequest(**defaults)


def _make_subagent_request(**overrides) -> SubagentRequest:
    defaults = {
        "goal": "analyze module",
        "success_criteria": "produce summary",
        "context_summary": "ctx",
        "sandbox_id": "sb-thread-shared",
        "artifacts_path": "/mnt/engram/user-data/workspace",
        "max_steps": 5,
        "timeout_seconds": 10,
    }
    defaults.update(overrides)
    return SubagentRequest(**defaults)


# ---------------------------------------------------------------------------
# Scenario 6: max_spawn_depth=1 硬门禁、并发超时收敛与 SandboxBinder 一致性
# ---------------------------------------------------------------------------


class TestScenario6SpawnDepthTimeoutAndSandboxBinder:
    def test_max_spawn_depth_locked_at_1(self) -> None:
        assert MAX_SPAWN_DEPTH == 1
        with pytest.raises(ValueError, match="max_spawn_depth"):
            SubagentRuntime(agent_factory=lambda: MagicMock(), max_spawn_depth=2)
        with pytest.raises(ValueError, match="max_spawn_depth"):
            SubagentRuntime(agent_factory=lambda: MagicMock(), max_spawn_depth=0)

    def test_leaf_subagent_cannot_recursively_spawn_via_runtime(self) -> None:
        """Leaf subagent 内部尝试再次调用 SubagentRuntime.invoke/spawn → SubagentSpawnDepthError。"""
        nested_called = False
        rt_holder: list[SubagentRuntime] = []

        class _RecursiveAgent:
            def invoke(self, state, config=None):
                nonlocal nested_called
                assert get_spawn_depth() == 1
                # 尝试二次派生：必须被硬门禁直接拦截
                rt_holder[0].invoke(_make_specialist_request(goal="nested child"))
                nested_called = True
                return {"messages": [MagicMock(content="should never reach")]}

        rt = SubagentRuntime(agent_factory=_RecursiveAgent)
        rt_holder.append(rt)

        with pytest.raises(SubagentSpawnDepthError) as exc_info:
            rt.invoke(_make_specialist_request(goal="outer subagent"))

        assert not nested_called
        assert exc_info.value.details["max_depth"] == 1
        assert get_spawn_depth() == 0

    def test_leaf_subagent_cannot_recursively_call_delegate_tools(self) -> None:
        """Leaf subagent 即使拿到 delegate_to_subagent / delegate_to_codex 工具，调用也被硬门禁阻断。"""
        inner_provider = MagicMock()
        inner_specialist = MagicMock()
        cs = MagicMock()
        cs.summarize.return_value = "ctx"
        rs = SelfCopyResultSummarizer()

        subagent_tool = make_subagent_tool(inner_provider, cs, rs)
        codex_tool = make_specialist_tool("codex", inner_specialist, cs, rs)
        captured_responses: list[dict] = []

        class _ToolCallingLeafAgent:
            def invoke(self, state, config=None):
                resp1 = json.loads(
                    subagent_tool.invoke({"goal": "nested", "success_criteria": "ok"})
                )
                resp2 = json.loads(
                    codex_tool.invoke({"goal": "nested codex", "success_criteria": "ok"})
                )
                captured_responses.extend([resp1, resp2])
                return {"messages": [MagicMock(content="leaf completed without nesting")]}

        rt = SubagentRuntime(agent_factory=_ToolCallingLeafAgent)
        result = rt.spawn(_make_subagent_request())

        assert result.success is True
        assert len(captured_responses) == 2
        for resp in captured_responses:
            assert resp["success"] is False
            assert resp["error"]["type"] == "SubagentSpawnDepthError"
        inner_provider.spawn.assert_not_called()
        inner_specialist.invoke.assert_not_called()

    def test_concurrent_subagents_timeout_convergence_and_binder_cleanup(self) -> None:
        """并发子代理：慢任务按 timeout 收敛抛 SubagentTimeoutError，快任务正常完成，SandboxBinder 无残留绑定。"""
        provider = LocalSandboxProvider()
        shared_sid = provider.acquire("thread-concurrent-1", user_id="u1")
        binder = PerSubagentBinder(sandbox_provider=provider)
        set_sandbox_id(None)

        def make_agent(delay: float, label: str):
            class _TimedAgent:
                def invoke(self, state, config=None):
                    assert state["sandbox"]["sandbox_id"] == shared_sid
                    assert get_sandbox_id() == shared_sid
                    cancel_ev = (config or {}).get("configurable", {}).get("cancel_event")
                    if cancel_ev is not None:
                        cancel_ev.wait(timeout=delay)
                    else:
                        time.sleep(delay)
                    return {"messages": [MagicMock(content=f"done:{label}")]}

            return _TimedAgent

        slow_rt = SubagentRuntime(
            agent_factory=make_agent(2.0, "slow"),
            sandbox_binder=binder,
        )
        fast_rt = SubagentRuntime(
            agent_factory=make_agent(0.05, "fast"),
            sandbox_binder=binder,
        )

        start = time.monotonic()
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f_slow = pool.submit(
                slow_rt.invoke,
                _make_specialist_request(sandbox_id=shared_sid, timeout_seconds=0.2),
            )
            f_fast = pool.submit(
                fast_rt.invoke,
                _make_specialist_request(sandbox_id=shared_sid, timeout_seconds=2.0),
            )

            fast_res = f_fast.result(timeout=5.0)
            with pytest.raises(SubagentTimeoutError):
                f_slow.result(timeout=5.0)

        elapsed = time.monotonic() - start
        assert fast_res.raw_output == "done:fast"
        assert elapsed < 1.5
        # 并发退出与超时后，所有绑定均已释放且调用线程 ContextVar 已恢复
        assert binder.active_bindings() == ()
        assert get_sandbox_id() is None
        assert get_spawn_depth() == 0

    def test_sandbox_binder_enforces_shared_thread_sandbox_consistency(self) -> None:
        """PerSubagentBinder 必须复用已有 thread sandbox_id，拒绝不存在或空 sandbox_id。"""
        provider = LocalSandboxProvider()
        shared_sid = provider.acquire("thread-shared-consistency", user_id="u1")
        binder = PerSubagentBinder(sandbox_provider=provider)

        with patch.object(provider, "acquire") as mock_acquire:
            with binder.bind_context("subagent", shared_sid) as bound:
                assert bound.sandbox_id == shared_sid
                assert bound.specialist_name == "subagent"
                assert get_sandbox_id() == shared_sid
                assert len(binder.active_bindings()) == 1
            mock_acquire.assert_not_called()

        assert binder.active_bindings() == ()
        assert get_sandbox_id() is None

        with pytest.raises(ValueError, match="not found"):
            binder.bind("subagent", "nonexistent-sandbox-id")
        with pytest.raises(ValueError, match="non-empty"):
            binder.bind("subagent", "")

    def test_subagent_timeout_cancels_worker_and_blocks_late_sandbox_writes(
        self, tmp_path: Path
    ) -> None:
        """超时后立即置位 cancel_event + 中断工作线程确认停止，且彻底阻断任何延迟沙箱写入副作用。"""
        from engram.backend.agents.multiagent.runtimes.subagent_runtime import (
            is_subagent_cancelled,
        )
        from engram.backend.agents.sandbox.types import PathMapping

        ws = tmp_path / "ws"
        ws.mkdir()
        provider = LocalSandboxProvider(
            path_mappings=[PathMapping("/mnt/engram/user-data/workspace", str(ws))]
        )
        sid = provider.acquire("thread-cancel-1", user_id="u1")
        sandbox = provider.get(sid)
        assert sandbox is not None
        binder = PerSubagentBinder(sandbox_provider=provider)

        late_side_effect_ran = False
        blocked_write_exc: list[Exception] = []

        class _SlowMutatingAgent:
            def invoke(self, state, config=None):
                nonlocal late_side_effect_ran
                cancel_ev = (config or {}).get("configurable", {}).get("cancel_event")
                assert cancel_ev is not None
                # 模拟长耗时协作等待，超时触发取消后尝试延迟写盘
                cancel_ev.wait(timeout=2.0)
                assert is_subagent_cancelled() is True
                try:
                    sandbox.write_file(
                        "/mnt/engram/user-data/workspace/late_side_effect.txt",
                        "must-never-write",
                    )
                    late_side_effect_ran = True
                except Exception as exc:  # noqa: BLE001
                    blocked_write_exc.append(exc)
                    raise
                return {"messages": [MagicMock(content="should not return")]}

        rt = SubagentRuntime(
            agent_factory=_SlowMutatingAgent,
            sandbox_binder=binder,
            cancel_grace_seconds=0.5,
        )
        with pytest.raises(SubagentTimeoutError) as exc_info:
            rt.invoke(_make_specialist_request(sandbox_id=sid, timeout_seconds=0.15))

        assert exc_info.value.details["cancelled"] is True
        assert exc_info.value.details["stopped"] is True
        assert late_side_effect_ran is False
        assert not (ws / "late_side_effect.txt").exists()
        assert binder.active_bindings() == ()

    def test_non_cooperative_blocking_subagent_defers_sandbox_unbind_until_exit(
        self, tmp_path: Path
    ) -> None:
        """工作线程滞留于不可中断阻塞时：超时返回 stopped=False 且不提前解绑 sandbox，待线程退出后自动解绑并阻断写副作用。"""
        import threading
        from engram.backend.agents.sandbox.exceptions import SandboxRuntimeError
        from engram.backend.agents.sandbox.types import PathMapping

        ws = tmp_path / "ws_block"
        ws.mkdir()
        provider = LocalSandboxProvider(
            path_mappings=[PathMapping("/mnt/engram/user-data/workspace", str(ws))]
        )
        sid = provider.acquire("thread-blocking-1", user_id="u1")
        sandbox = provider.get(sid)
        assert sandbox is not None
        binder = PerSubagentBinder(sandbox_provider=provider)

        entered = threading.Event()
        release = threading.Event()
        late_write_blocked = threading.Event()

        class _BlockingAgent:
            def invoke(self, state, config=None):
                entered.set()
                # 忽略 cancel_event，模拟不响应协作取消的外部阻塞调用
                while not release.is_set():
                    try:
                        release.wait(timeout=0.05)
                    except SubagentTimeoutError:
                        # 即使外部代码吞掉异常，也要验证绑定不提前解除且写入被阻断
                        continue
                try:
                    sandbox.write_file(
                        "/mnt/engram/user-data/workspace/should_fail.txt", "late"
                    )
                except SandboxRuntimeError:
                    late_write_blocked.set()
                return {"messages": [MagicMock(content="late exit")]}

        rt = SubagentRuntime(
            agent_factory=_BlockingAgent,
            sandbox_binder=binder,
            cancel_grace_seconds=0.1,
        )
        with pytest.raises(SubagentTimeoutError) as exc_info:
            rt.invoke(_make_specialist_request(sandbox_id=sid, timeout_seconds=0.1))

        assert entered.is_set()
        assert exc_info.value.details["cancelled"] is True
        assert exc_info.value.details["stopped"] is False
        # 线程仍在运行，sandbox 绑定不得被调用方提前解除
        assert len(binder.active_bindings()) == 1

        # 放行阻塞线程：退出后自动解除绑定，且期间尝试写盘被 SandboxRuntimeError 拦截
        release.set()
        assert late_write_blocked.wait(timeout=2.0)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and binder.active_bindings():
            time.sleep(0.02)
        assert binder.active_bindings() == ()
        assert not (ws / "should_fail.txt").exists()


# ---------------------------------------------------------------------------
# Scenario 7: 子代理异常、输出、摘要、ArtifactRef 与持久化日志零凭据泄漏
# ---------------------------------------------------------------------------


_SECRET_OPENAI = "sk-proj-TestLeakSecret1234567890"
_SECRET_ANTHROPIC = "sk-ant-api03-SecretAnthropicKey999"
_SECRET_BEARER = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.sig123"
_SECRET_DSN_PASS = "Sup3rS3cretDbPass!"
_SECRET_ENV_VAL = "custom-deepseek-raw-secret-987654"
_ALL_SECRETS = (
    _SECRET_OPENAI,
    _SECRET_ANTHROPIC,
    _SECRET_BEARER,
    _SECRET_DSN_PASS,
    _SECRET_ENV_VAL,
)


def _assert_zero_secret_leak(payload: str) -> None:
    for secret in _ALL_SECRETS:
        assert secret not in payload, f"plaintext secret leaked: {secret!r} in {payload!r}"


class TestScenario7ZeroCredentialLeakage:
    def test_redact_secrets_covers_all_patterns_and_env(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DEEPSEEK_API_KEY", _SECRET_ENV_VAL)
        sample = (
            f"openai={_SECRET_OPENAI} "
            f"anthropic={_SECRET_ANTHROPIC} "
            f"Authorization: Bearer {_SECRET_BEARER} "
            f"dsn=postgresql://admin:{_SECRET_DSN_PASS}@db.internal:5432/engram "
            f"env_val={_SECRET_ENV_VAL}"
        )
        redacted = redact_secrets(sample)
        _assert_zero_secret_leak(redacted)
        assert REDACTED in redacted
        # 非敏感主机名与库名保留可读性
        assert "db.internal:5432/engram" in redacted

    def test_redact_secrets_covers_json_kv_and_token_secret_env_vars(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MY_APP_TOKEN", "raw-env-token-112233")
        monkeypatch.setenv("MY_APP_SECRET", "raw-env-secret-445566")
        payload = json.dumps(
            {
                "api_key": "MyCustomKey99",
                "token": "MyRawTok77",
                "secret": "MySec88",
                "password": "MyJsonPass66",
                "note": "raw-env-token-112233 and raw-env-secret-445566",
            }
        )
        redacted = redact_secrets(payload)
        for leaked in (
            "MyCustomKey99",
            "MyRawTok77",
            "MySec88",
            "MyJsonPass66",
            "raw-env-token-112233",
            "raw-env-secret-445566",
        ):
            assert leaked not in redacted, f"JSON/env secret leaked: {leaked!r} in {redacted!r}"
        assert REDACTED in redacted

    def test_subagent_and_specialist_runtimes_redact_crashes_and_outputs(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DEEPSEEK_API_KEY", _SECRET_ENV_VAL)
        secret_blob = (
            f"Auth failed with {_SECRET_OPENAI}, Bearer {_SECRET_BEARER}, "
            f"postgresql://user:{_SECRET_DSN_PASS}@localhost:5432/app, "
            f"env={_SECRET_ENV_VAL}"
        )

        # 1. SubagentRuntime 崩溃栈脱敏
        crashing_agent = MagicMock()
        crashing_agent.invoke.side_effect = RuntimeError(secret_blob)
        sub_rt = SubagentRuntime(agent_factory=lambda: crashing_agent)
        with pytest.raises(SpecialistCrashError) as sub_exc:
            sub_rt.invoke(_make_specialist_request())
        _assert_zero_secret_leak(str(sub_exc.value))
        assert sub_exc.value.__cause__ is None
        assert sub_exc.value.__context__ is None
        assert REDACTED in str(sub_exc.value)

        # 2. SubagentRuntime 正常输出脱敏
        leaky_agent = MagicMock()
        leaky_agent.invoke.return_value = {"messages": [MagicMock(content=secret_blob)]}
        sub_out = SubagentRuntime(agent_factory=lambda: leaky_agent).invoke(
            _make_specialist_request()
        )
        _assert_zero_secret_leak(sub_out.raw_output)

        # 3. ClaudeCodeRuntime 非零退出 stderr 与正常 stdout 脱敏
        claude_rt = ClaudeCodeRuntime()
        fail_proc = MagicMock(returncode=1, stdout="", stderr=secret_blob)
        with (
            patch("subprocess.run", return_value=fail_proc),
            pytest.raises(SpecialistCrashError) as claude_exc,
        ):
            claude_rt.invoke(_make_specialist_request())
        _assert_zero_secret_leak(str(claude_exc.value))

        ok_proc = MagicMock(returncode=0, stdout=secret_blob, stderr="")
        with patch("subprocess.run", return_value=ok_proc):
            claude_out = claude_rt.invoke(_make_specialist_request())
        _assert_zero_secret_leak(claude_out.raw_output)

        # 4. CodexRuntime 异常脱敏
        codex_rt = CodexRuntime()
        with (
            patch.object(
                codex_rt, "_run_acp_session", side_effect=RuntimeError(secret_blob)
            ),
            pytest.raises(SpecialistCrashError) as codex_exc,
        ):
            codex_rt.invoke(_make_specialist_request())
        _assert_zero_secret_leak(str(codex_exc.value))
        assert codex_exc.value.__cause__ is None
        assert codex_exc.value.__context__ is None

        # 5. PiRuntime 异常脱敏
        pi_rt = PiRuntime()
        with (
            patch.object(
                pi_rt, "_run_rpc_session", side_effect=RuntimeError(secret_blob)
            ),
            pytest.raises(SpecialistCrashError) as pi_exc,
        ):
            pi_rt.invoke(_make_specialist_request())
        _assert_zero_secret_leak(str(pi_exc.value))
        assert pi_exc.value.__cause__ is None
        assert pi_exc.value.__context__ is None

    def test_result_summarizers_tools_middleware_and_metrics_zero_leak(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DEEPSEEK_API_KEY", _SECRET_ENV_VAL)
        secret_text = (
            f"Used {_SECRET_ANTHROPIC} and Bearer {_SECRET_BEARER} "
            f"against postgresql://eng:{_SECRET_DSN_PASS}@pg:5432/engram "
            f"with {_SECRET_ENV_VAL}"
        )
        leaky_artifact = ArtifactRef(
            path=f"/mnt/engram/user-data/workspace/log_{_SECRET_OPENAI}.txt",
            artifact_type="report",
            specialist_name="pi",
            description=f"token=Bearer {_SECRET_BEARER}",
        )

        # 1. SelfCopyResultSummarizer & PiResultSummarizer 脱敏 summary、gap_analysis 与 ArtifactRef
        for summarizer in (SelfCopyResultSummarizer(), PiResultSummarizer()):
            res = summarizer.summarize(
                raw_output=f"## What You Did\n{secret_text}\n## Success\nno\n## Gaps\n{secret_text}",
                artifacts=[leaky_artifact],
                goal="g",
                success_criteria="sc",
            )
            _assert_zero_secret_leak(res.summary)
            _assert_zero_secret_leak(res.gap_analysis)
            for art in res.artifacts:
                _assert_zero_secret_leak(art.path)
                _assert_zero_secret_leak(art.description)

        # 2. make_specialist_tool 返回 JSON 脱敏（含成功与失败路径）
        specialist = MagicMock()
        specialist.name = "codex"
        specialist.invoke.return_value = SpecialistRawResult(
            raw_output=secret_text,
            artifacts=(leaky_artifact,),
        )
        cs = MagicMock()
        cs.summarize.return_value = "ctx"
        tool = make_specialist_tool("codex", specialist, cs, SelfCopyResultSummarizer())
        ok_json = tool.invoke({"goal": "g", "success_criteria": "sc"})
        _assert_zero_secret_leak(ok_json)

        specialist.invoke.side_effect = SpecialistCrashError(secret_text)
        err_json = tool.invoke({"goal": "g", "success_criteria": "sc"})
        _assert_zero_secret_leak(err_json)

        # 3. OrchestrationMiddleware 异常转 ToolMessage 脱敏
        mw = OrchestrationMiddleware()
        req = MagicMock()
        req.tool_call = {"name": "delegate_to_codex", "id": "call-sec-1", "args": {}}
        req.state = {"messages": [], "sandbox": {"sandbox_id": "sb1"}}
        cmd = mw.wrap_tool_call(req, MagicMock(side_effect=RuntimeError(secret_text)))
        tool_msg_content = str(cmd.update["messages"][0].content)
        _assert_zero_secret_leak(tool_msg_content)
        assert REDACTED in tool_msg_content

        # 4. MultiAgentMetricsStore 持久化日志（PostgreSQL SQL 参数）与 InMemoryMultiAgentMetricsStore 脱敏
        recorded_sql: list[tuple[str, object]] = []

        class _FakeCursor:
            def fetchone(self):
                return None

            def fetchall(self):
                return []

        class _FakeConn:
            @contextmanager
            def transaction(self):
                yield

            def execute(self, sql: str, params=None):
                recorded_sql.append((sql, params))
                return _FakeCursor()

        class _FakePool:
            @contextmanager
            def connection(self):
                yield _FakeConn()

        store = MultiAgentMetricsStore(pool=_FakePool())  # type: ignore[arg-type]
        store.record_judgment(
            run_id="run-sec-1",
            specialist_name="codex",
            success=False,
            gap_analysis=secret_text,
        )
        store.save_decision_log(
            DecisionLogRecord(
                log_id="log-sec-1",
                specialist_name="codex",
                task_id="task-sec-1",
                goal=f"connect {secret_text}",
                success_criteria=f"verify {_SECRET_OPENAI}",
                failure_category=None,
                success_criteria_met=0,
                lesson_text=f"avoid leaking Bearer {_SECRET_BEARER}",
                timestamp="2026-12-04T00:00:00Z",
            )
        )

        # 直接扫描即将写入 PostgreSQL 的全部 SQL 参数，确认零明文凭据落盘
        write_params = [
            params
            for sql, params in recorded_sql
            if "INSERT INTO specialist_judgments" in sql
            or "INSERT INTO specialist_decision_log" in sql
        ]
        assert len(write_params) == 2
        persisted_dump = json.dumps(write_params, default=str)
        _assert_zero_secret_leak(persisted_dump)
        assert REDACTED in persisted_dump

        mem_store = InMemoryMultiAgentMetricsStore()
        mem_store.record_judgment(
            run_id="run-sec-2",
            specialist_name="codex",
            success=False,
            gap_analysis=secret_text,
        )
        mem_store.save_decision_log(
            DecisionLogRecord(
                log_id="log-sec-2",
                specialist_name="codex",
                task_id="task-sec-2",
                goal=f"connect {secret_text}",
                success_criteria=f"verify {_SECRET_OPENAI}",
                failure_category=None,
                success_criteria_met=0,
                lesson_text=f"avoid leaking Bearer {_SECRET_BEARER}",
                timestamp="2026-12-04T00:00:00Z",
            )
        )
        mem_logs = mem_store.get_decision_logs("codex", None, 10)
        mem_dump = json.dumps(
            {
                "judgments": mem_store._judgments,
                "decisions": [
                    (r.goal, r.success_criteria, r.lesson_text) for r in mem_logs
                ],
            }
        )
        _assert_zero_secret_leak(mem_dump)
        assert REDACTED in mem_dump
