"""Phase 3B 阻断性安全门禁测试 — MCP 并发锁、权限回收、全链路凭据脱敏与 fallback 降级审计。"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from unittest.mock import patch

import pytest
from langchain_core.messages import ToolMessage
from langchain_core.tools import tool

from engram.backend.agents.mcp import (
    McpAuditMiddleware,
    McpConfig,
    McpManager,
    McpServerConfig,
    ToolEntry,
    ToolRegistry,
    save_mcp_config,
)
from engram.backend.agents.mcp.guards import CredentialSanitizer


@tool("srv_keep_tool")
def _srv_keep_tool(q: str) -> str:
    """keep"""
    return f"keep:{q}"


@tool("srv_remove_tool")
def _srv_remove_tool(q: str) -> str:
    """remove"""
    return f"remove:{q}"


@tool("srv_disable_tool")
def _srv_disable_tool(q: str) -> str:
    """disable"""
    return f"disable:{q}"


@tool("srv_dyn_tool")
def _srv_dyn_tool(q: str) -> str:
    """dynamic"""
    return f"dyn:{q}"


@tool("primary_mcp_search")
def _primary_mcp_search(query: str) -> str:
    """primary mcp"""
    return f"primary:{query}"


@tool("builtin_safe_search")
def _builtin_safe_search(query: str) -> str:
    """builtin fallback"""
    return f"builtin:{query}"


class _FakeJournal:
    def __init__(self) -> None:
        self.events: list[dict] = []

    def append(self, event_type: str, payload: dict | None = None) -> None:
        self.events.append({"event_type": event_type, "payload": payload or {}})


class _FakeRuntime:
    def __init__(self, journal: _FakeJournal) -> None:
        self.context = {"journal": journal}


class _FakeRequest:
    def __init__(self, tool_call: dict, runtime: _FakeRuntime) -> None:
        self.tool_call = tool_call
        self.runtime = runtime
        self.state: dict = {}


# ── 1. 并发 refresh + add_server 互斥与无脏工具残留 ───────────────────────


def test_concurrent_refresh_and_add_server_serialized_without_stale_tools(tmp_path: Path) -> None:
    """refresh() 与 add_server() 共享 _lifecycle_lock 串行完成，移除的 server 工具绝不残留。"""
    yaml_path = tmp_path / "mcp_servers.yaml"
    yaml_path.write_text(
        "servers:\n"
        "  srv_keep:\n"
        "    transport: http\n"
        "    url: https://keep.example.com/mcp\n"
        "    enabled: true\n"
        "  srv_old:\n"
        "    transport: http\n"
        "    url: https://old.example.com/mcp\n"
        "    enabled: true\n",
        encoding="utf-8",
    )

    active_ops = 0
    max_concurrent_ops = 0
    tool_map = {
        "srv_keep": [_srv_keep_tool],
        "srv_old": [_srv_remove_tool],
        "srv_dyn": [_srv_dyn_tool],
    }

    class _SlowFakeClient:
        def __init__(self, connections: dict) -> None:
            self._name = next(iter(connections.keys()))

        async def get_tools(self):
            nonlocal active_ops, max_concurrent_ops
            active_ops += 1
            max_concurrent_ops = max(max_concurrent_ops, active_ops)
            try:
                await asyncio.sleep(0.03)
                return list(tool_map[self._name])
            finally:
                active_ops -= 1

        async def __aexit__(self, *args):
            return None

    async def _run() -> McpManager:
        nonlocal max_concurrent_ops
        with patch("engram.backend.agents.mcp.loader.MultiServerMCPClient", side_effect=_SlowFakeClient):
            from engram.backend.agents.mcp.config import load_mcp_config

            mgr = McpManager(
                load_mcp_config(str(yaml_path)),
                config_path=str(yaml_path),
                reload_from_disk=True,
            )
            await mgr.load_startup()
            assert {t.name for t in mgr.get_tools(["core", "deferred"])} == {
                "srv_keep_tool",
                "srv_remove_tool",
            }
            # 重置并发计数，专门观测 refresh() + add_server() 并发临界区
            max_concurrent_ops = 0

            # 更新磁盘配置：移除 srv_old，保留 srv_keep
            yaml_path.write_text(
                "servers:\n"
                "  srv_keep:\n"
                "    transport: http\n"
                "    url: https://keep.example.com/mcp\n"
                "    enabled: true\n",
                encoding="utf-8",
            )
            dyn_cfg = McpServerConfig(
                name="srv_dyn",
                transport="http",
                url="https://dyn.example.com/mcp",
                enabled=True,
            )
            # 并发触发 refresh 与 add_server
            refresh_task = asyncio.create_task(mgr.refresh())
            await asyncio.sleep(0.005)
            add_task = asyncio.create_task(mgr.add_server(dyn_cfg))
            _, added = await asyncio.gather(refresh_task, add_task)
            assert added is True
            return mgr

    mgr = asyncio.run(_run())
    # refresh 内部只有 1 个 enabled server（srv_keep），与 add_server(srv_dyn) 互斥，因此最大并发必为 1
    assert max_concurrent_ops == 1
    assert mgr.registry.get("srv_remove_tool") is None
    assert {t.name for t in mgr.get_tools(["core", "deferred"])} == {
        "srv_keep_tool",
        "srv_dyn_tool",
    }


def test_refresh_revokes_removed_and_disabled_server_tools(tmp_path: Path) -> None:
    """热重载后，已移除或 enabled=false 的 server 工具从 ToolRegistry 彻底摘除且不可检索。"""
    yaml_path = tmp_path / "mcp_servers.yaml"
    yaml_path.write_text(
        "servers:\n"
        "  srv_keep:\n"
        "    transport: http\n"
        "    url: https://keep.example.com/mcp\n"
        "    enabled: true\n"
        "  srv_disable:\n"
        "    transport: http\n"
        "    url: https://disable.example.com/mcp\n"
        "    enabled: true\n"
        "  srv_remove:\n"
        "    transport: http\n"
        "    url: https://remove.example.com/mcp\n"
        "    enabled: true\n",
        encoding="utf-8",
    )

    closed: list[str] = []
    tool_map = {
        "srv_keep": [_srv_keep_tool],
        "srv_disable": [_srv_disable_tool],
        "srv_remove": [_srv_remove_tool],
    }

    class _FakeClient:
        def __init__(self, connections: dict) -> None:
            self._name = next(iter(connections.keys()))

        async def get_tools(self):
            return list(tool_map[self._name])

        async def __aexit__(self, *args):
            closed.append(self._name)

    with patch("engram.backend.agents.mcp.loader.MultiServerMCPClient", side_effect=_FakeClient):
        from engram.backend.agents.mcp.config import load_mcp_config

        mgr = McpManager(
            load_mcp_config(str(yaml_path)),
            config_path=str(yaml_path),
            reload_from_disk=True,
        )
        asyncio.run(mgr.load_startup())
        assert {t.name for t in mgr.get_tools(["core", "deferred"])} == {
            "srv_keep_tool",
            "srv_disable_tool",
            "srv_remove_tool",
        }

        # 禁用 srv_disable、移除 srv_remove
        yaml_path.write_text(
            "servers:\n"
            "  srv_keep:\n"
            "    transport: http\n"
            "    url: https://keep.example.com/mcp\n"
            "    enabled: true\n"
            "  srv_disable:\n"
            "    transport: http\n"
            "    url: https://disable.example.com/mcp\n"
            "    enabled: false\n",
            encoding="utf-8",
        )
        asyncio.run(mgr.refresh())

    assert "srv_disable" in closed
    assert "srv_remove" in closed
    assert mgr.registry.get("srv_disable_tool") is None
    assert mgr.registry.get("srv_remove_tool") is None
    assert mgr.registry.get("srv_keep_tool") is not None
    assert [t.name for t in mgr.get_tools(["core", "deferred", "sandbox"])] == ["srv_keep_tool"]


def test_failed_add_server_does_not_pollute_registry_or_disk_yaml(tmp_path: Path) -> None:
    """add_server 超时或报错时返回 False，现有 ToolRegistry 与磁盘 YAML 保持原状不变。"""
    yaml_path = tmp_path / "mcp_servers.yaml"
    initial_yaml = (
        "servers:\n"
        "  srv_keep:\n"
        "    transport: http\n"
        "    url: https://keep.example.com/mcp\n"
        "    enabled: true\n"
    )
    yaml_path.write_text(initial_yaml, encoding="utf-8")

    class _ClientSwitch:
        def __init__(self, connections: dict) -> None:
            self._name = next(iter(connections.keys()))

        async def get_tools(self):
            if self._name == "srv_keep":
                return [_srv_keep_tool]
            if self._name == "srv_timeout":
                await asyncio.sleep(5)
                return [_srv_dyn_tool]
            raise ConnectionError("refused by remote")

        async def __aexit__(self, *args):
            return None

    with patch("engram.backend.agents.mcp.loader.MultiServerMCPClient", side_effect=_ClientSwitch):
        from engram.backend.agents.mcp.config import load_mcp_config

        mgr = McpManager(
            load_mcp_config(str(yaml_path)),
            config_path=str(yaml_path),
            reload_from_disk=True,
        )
        asyncio.run(mgr.load_startup())

        timeout_cfg = McpServerConfig(
            name="srv_timeout",
            transport="http",
            url="https://timeout.example.com/mcp",
            connect_timeout=0.05,  # type: ignore[arg-type]
        )
        error_cfg = McpServerConfig(
            name="srv_err",
            transport="http",
            url="https://err.example.com/mcp",
        )
        assert asyncio.run(mgr.add_server(timeout_cfg)) is False
        assert asyncio.run(mgr.add_server(error_cfg)) is False

    # 注册表与配置未受污染
    assert [t.name for t in mgr.get_tools(["core", "deferred"])] == ["srv_keep_tool"]
    assert [s["name"] for s in mgr.list_servers()] == ["srv_keep"]
    assert yaml_path.read_text(encoding="utf-8") == initial_yaml


# ── 2. 全链路凭据脱敏（Bearer / API Key / user:pass@host URL） ────────────


def test_credential_sanitizer_covers_bearer_apikey_and_url_credentials() -> None:
    """CredentialSanitizer 覆盖 Bearer、API Key、带密码 URL，并保留 ${VAR} 占位符与正常文本。"""
    s = CredentialSanitizer()
    raw = (
        "connect https://alice:SuperPass99!@mcp.internal:8443/sse?api_key=RawKeyABC123 "
        "failed: Authorization: Bearer eyJhbGciOi.secretPayload.sig99 "
        "key=sk-proj-abcdefghijklmnopqrstuvwxyz9999 "
        "pat=ghp_abcdefghijklmnopqrstuvwxyz0123456789"
    )
    cleaned = s.sanitize_text(raw)
    assert cleaned == s.sanitize_error(raw)
    for leaked in (
        "SuperPass99!",
        "alice:SuperPass99!",
        "RawKeyABC123",
        "eyJhbGciOi.secretPayload.sig99",
        "sk-proj-abcdefghijklmnopqrstuvwxyz9999",
        "ghp_abcdefghijklmnopqrstuvwxyz0123456789",
    ):
        assert leaked not in cleaned, f"leaked secret {leaked!r} in {cleaned!r}"
    assert "https://[REDACTED]@mcp.internal:8443/sse" in cleaned
    assert "[REDACTED]" in cleaned

    # 保留 ${VAR} 占位符与无凭据文本
    placeholder_url = "https://example.com/mcp?token=${MCP_TOKEN}"
    assert s.sanitize_text(placeholder_url) == placeholder_url
    assert s.sanitize_text("timeout connecting to example.com") == "timeout connecting to example.com"


def test_add_server_and_startup_failure_logs_and_health_zero_plaintext_leak(
    caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    """add_server / load_startup / refresh 失败时的 logger 日志与 list_servers() 摘要零明文泄漏。"""
    secret_bearer = "Bearer super_jwt_token_xyz987654"
    secret_apikey = "sk-live-secretapikey98765432101234"
    secret_url_pw = "UltraSecretUrlPw42!"
    raw_err = (
        f"handshake failed for https://svcuser:{secret_url_pw}@mcp.corp.local/sse "
        f"with {secret_bearer} and api_key={secret_apikey}"
    )

    class _LeakClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def get_tools(self):
            raise RuntimeError(raw_err)

        async def __aexit__(self, *args):
            return None

    cfg = McpConfig(
        servers={
            "broken_srv": McpServerConfig(
                name="broken_srv",
                transport="http",
                url=f"https://svcuser:{secret_url_pw}@mcp.corp.local/sse",
                headers={"Authorization": secret_bearer},
            )
        }
    )
    mgr = McpManager(cfg, config_path=str(tmp_path / "mcp.yaml"))

    with (
        caplog.at_level(logging.WARNING, logger="engram.backend.agents.mcp"),
        patch("engram.backend.agents.mcp.loader.MultiServerMCPClient", side_effect=_LeakClient),
    ):
        asyncio.run(mgr.load_startup())
        asyncio.run(mgr.refresh(reload_config=False))
        added = asyncio.run(
            mgr.add_server(
                McpServerConfig(
                    name="dyn_broken",
                    transport="http",
                    url=f"https://svcuser:{secret_url_pw}@mcp.corp.local/sse",
                    headers={"Authorization": secret_bearer},
                )
            )
        )

    assert added is False
    all_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "add_server dyn_broken failed:" in all_logs
    assert "server broken_srv failed:" in all_logs
    assert "refresh server broken_srv failed:" in all_logs
    assert "[REDACTED]" in all_logs

    # logger 与 health 摘要均不得出现任何明文秘钥
    servers = mgr.list_servers()
    health_err = servers[0].get("error", "")
    dyn_health_err = (mgr.loader.get_server_health("dyn_broken") or {}).get("error", "")
    assert "[REDACTED]" in health_err
    assert "[REDACTED]" in dyn_health_err
    for blob in (all_logs, health_err, dyn_health_err):
        assert "super_jwt_token_xyz987654" not in blob
        assert secret_apikey not in blob
        assert secret_url_pw not in blob


def test_save_mcp_config_redacts_url_credentials_and_sensitive_headers_env(tmp_path: Path) -> None:
    """save_mcp_config 持久化 YAML 不写入带密码 URL、Bearer、API Key 或敏感 env 明文。"""
    cfg = McpConfig(
        servers={
            "remote_api": McpServerConfig(
                name="remote_api",
                transport="http",
                url="https://admin:UrlPwSecret88!@mcp.example.com/sse?token=QueryTok77",
                headers={
                    "Authorization": "Bearer HeaderBearer66",
                    "X-API-Key": "custom_raw_api_key_55",
                    "X-Trace": "keep-plain-trace",
                },
            ),
            "local_stdio": McpServerConfig(
                name="local_stdio",
                transport="stdio",
                command="python",
                args=["-m", "fake_mcp"],
                env={
                    "OPENAI_API_KEY": "sk-proj-secretkey123456789012345",
                    "CUSTOM_SECRET": "plain_secret_value_44",
                    "LOG_LEVEL": "INFO",
                },
            ),
        }
    )
    out = tmp_path / "mcp_servers.yaml"
    save_mcp_config(cfg, str(out))
    content = out.read_text(encoding="utf-8")

    for forbidden in (
        "UrlPwSecret88!",
        "QueryTok77",
        "HeaderBearer66",
        "custom_raw_api_key_55",
        "sk-proj-secretkey123456789012345",
        "plain_secret_value_44",
    ):
        assert forbidden not in content, f"plaintext secret persisted to YAML: {forbidden}"

    assert "${AUTHORIZATION}" in content
    assert "${X_API_KEY}" in content
    assert "${OPENAI_API_KEY}" in content
    assert "${CUSTOM_SECRET}" in content
    assert "keep-plain-trace" in content
    assert "INFO" in content


def test_save_mcp_config_sanitizes_stdio_args_dsn_and_preserves_placeholders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """save_mcp_config 脱敏 stdio args 与 DATABASE_URL，且保留已有 server 的 ${VAR} 占位符。"""
    from engram.backend.agents.mcp.config import load_mcp_config

    monkeypatch.setenv("PG_DSN", "postgresql://pguser:LivePgPass999!@db.internal:5432/engram")
    yaml_path = tmp_path / "mcp_servers.yaml"
    yaml_path.write_text(
        "servers:\n"
        "  pg_srv:\n"
        "    transport: stdio\n"
        "    command: npx\n"
        "    args:\n"
        "      - -y\n"
        "      - '@modelcontextprotocol/server-postgres'\n"
        "      - '${PG_DSN}'\n"
        "    env:\n"
        "      PG_DSN: '${PG_DSN}'\n"
        "    enabled: true\n",
        encoding="utf-8",
    )

    loaded = load_mcp_config(str(yaml_path))
    # 运行时已插值，追加新 server 后落盘不得将 pg_srv 的 ${PG_DSN} 覆写为明文
    loaded.servers["new_stdio"] = McpServerConfig(
        name="new_stdio",
        transport="stdio",
        command="python",
        args=[
            "-m",
            "fake_mcp",
            "--dsn",
            "postgresql://svc:ArgPass88!@pg.local:5432/app",
            "--password",
            "SeparatedPasswordValue99",
            "--db-password",
            "PrefixedDbPassword55",
            "--api-token",
            "PrefixedApiToken44",
            "--token",
            "SeparatedTokenValue88",
            "-p",
            "ShortFlagSecret77",
            "--api-key=RawArgKey77",
        ],
        env={
            "DATABASE_URL": "postgresql://svc:DbEnvPass66!@pg.local:5432/app",
            "SAFE_FLAG": "1",
        },
    )
    save_mcp_config(loaded, str(yaml_path))
    persisted = yaml_path.read_text(encoding="utf-8")

    for forbidden in (
        "LivePgPass999!",
        "ArgPass88!",
        "SeparatedPasswordValue99",
        "PrefixedDbPassword55",
        "PrefixedApiToken44",
        "SeparatedTokenValue88",
        "ShortFlagSecret77",
        "RawArgKey77",
        "DbEnvPass66!",
    ):
        assert forbidden not in persisted, f"secret leaked into YAML: {forbidden}"
    assert "${PG_DSN}" in persisted
    assert "${DATABASE_URL}" in persisted
    assert "${PASSWORD}" in persisted
    assert "${TOKEN}" in persisted
    assert "SAFE_FLAG" in persisted


def test_non_sk_dynamic_env_and_server_env_secrets_redacted_in_logs_and_health(
    caplog: pytest.LogCaptureFixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """非 sk- 格式的环境变量密钥与 server.env 密钥在连接失败日志和 health 中均被脱敏。"""
    brave_secret = "BSA_plain_secret_99"
    custom_srv_secret = "plain_val_8899"
    monkeypatch.setenv("BRAVE_API_KEY", brave_secret)

    class _LeakPlainSecretClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def get_tools(self):
            raise RuntimeError(
                f"upstream rejected {brave_secret} and custom {custom_srv_secret}"
            )

        async def __aexit__(self, *args):
            return None

    mgr = McpManager(McpConfig(), config_path=str(tmp_path / "mcp.yaml"))
    with (
        caplog.at_level(logging.WARNING, logger="engram.backend.agents.mcp"),
        patch(
            "engram.backend.agents.mcp.loader.MultiServerMCPClient",
            side_effect=_LeakPlainSecretClient,
        ),
    ):
        added = asyncio.run(
            mgr.add_server(
                McpServerConfig(
                    name="brave_srv",
                    transport="stdio",
                    command="npx",
                    args=["-y", "@modelcontextprotocol/server-brave-search"],
                    env={"CUSTOM_SECRET": custom_srv_secret},
                )
            )
        )

    assert added is False
    logs = "\n".join(r.getMessage() for r in caplog.records)
    health_err = (mgr.loader.get_server_health("brave_srv") or {}).get("error", "")
    assert "[REDACTED]" in logs
    assert "[REDACTED]" in health_err
    for blob in (logs, health_err):
        assert brave_secret not in blob
        assert custom_srv_secret not in blob


def test_hyphenated_header_keys_registered_and_bare_secret_redacted() -> None:
    """X-API-Key / X-Auth-Token / Authorization 等带连字符头（含短凭据）及运行时 args 敏感值均被注册脱敏。"""
    sanitizer = CredentialSanitizer()
    sanitizer.register_mapping(
        {
            "X-API-Key": "k9x2z",
            "X-Auth-Token": "HyphenAuthTok77",
            "Authorization": "Bearer BareTokenAfterScheme99",
            "Content-Type": "application/json",
        }
    )
    sanitizer.register_args(
        ["-m", "fake_mcp", "--db-password", "RuntimeArgPass88", "--api-token=TokEq77"]
    )
    raw = (
        "upstream rejected k9x2z and HyphenAuthTok77 and BareTokenAfterScheme99 "
        "and RuntimeArgPass88 and TokEq77 (application/json)"
    )
    cleaned = sanitizer.sanitize_text(raw)
    for leaked in (
        "k9x2z",
        "HyphenAuthTok77",
        "BareTokenAfterScheme99",
        "RuntimeArgPass88",
        "TokEq77",
    ):
        assert leaked not in cleaned, f"registered secret leaked: {leaked!r} in {cleaned!r}"
    assert "application/json" in cleaned
    assert "[REDACTED]" in cleaned


# ── 3. fallback_chains 降级审计 + 调用异常凭据脱敏 ───────────────────────


def test_fallback_chain_degradation_and_credential_redaction_in_audit() -> None:
    """主工具熔断后走 fallback_chains 降级并记 tool.fallback 审计；失败异常与 args 均脱敏。"""
    cfg = McpConfig(
        fallback_chains={
            "primary_mcp_search": ["srv1:primary_mcp_search", "builtin:builtin_safe_search"],
        }
    )
    reg = ToolRegistry(cfg)
    reg.register(ToolEntry(tool=_primary_mcp_search, source="mcp", server_name="srv1"))
    reg.register(ToolEntry(tool=_builtin_safe_search, source="builtin"))

    journal = _FakeJournal()
    mw = McpAuditMiddleware(reg)

    # 先验证无 fallback 的异常 + 带凭据参数全脱敏
    reg_solo = ToolRegistry()
    reg_solo.register(ToolEntry(tool=_primary_mcp_search, source="mcp", server_name="srv1"))
    solo_journal = _FakeJournal()
    solo_mw = McpAuditMiddleware(reg_solo)
    solo_req = _FakeRequest(
        {
            "name": "primary_mcp_search",
            "id": "call_solo",
            "args": {"endpoint": "https://u:ArgPass99@db.local/api?token=ArgTok88"},
        },
        _FakeRuntime(solo_journal),
    )

    async def _fail_with_creds(_req):
        raise RuntimeError(
            "upstream https://u:ErrPass77@db.local/api failed with Bearer ErrBearer66"
        )

    with pytest.raises(RuntimeError) as exc_info:
        asyncio.run(solo_mw.awrap_tool_call(solo_req, _fail_with_creds))
    assert "ErrPass77" not in str(exc_info.value)
    assert "ErrBearer66" not in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    solo_evt = solo_journal.events[0]["payload"]
    assert "ArgPass99" not in solo_evt["args_summary"]
    assert "ArgTok88" not in solo_evt["args_summary"]
    assert "ErrPass77" not in solo_evt["error"]
    assert "ErrBearer66" not in solo_evt["error"]

    # 触发主工具熔断（连续 3 次失败）后验证 fallback_chains 透明降级
    for _ in range(3):
        reg.mark_unhealthy("primary_mcp_search")
    assert reg.get("primary_mcp_search").breaker.state == "open"

    fb_req = _FakeRequest(
        {"name": "primary_mcp_search", "id": "call_fb", "args": {"query": "phase3b"}},
        _FakeRuntime(journal),
    )

    async def _must_not_run(_req):
        raise AssertionError("open circuit must not invoke primary handler")

    msg = asyncio.run(mw.awrap_tool_call(fb_req, _must_not_run))
    assert isinstance(msg, ToolMessage)
    assert msg.content == "builtin:phase3b"
    fb_event = next(e for e in journal.events if e["event_type"] == "tool.fallback")
    assert fb_event["payload"]["primary_tool"] == "primary_mcp_search"
    assert fb_event["payload"]["fallback_tool"] == "builtin_safe_search"
    assert fb_event["payload"]["fallback_source"] == "builtin"
    assert fb_event["payload"]["reason"] == "circuit_open"
    ok_call = next(e for e in journal.events if e["event_type"] == "tool.call")
    assert ok_call["payload"]["status"] == "ok"
    assert ok_call["payload"]["tool_name"] == "builtin_safe_search"


def test_audit_middleware_sanitizes_json_kv_and_long_args_before_truncation() -> None:
    """McpAuditMiddleware 对 JSON 键值凭据及跨越 200 字符截断边界的长参数先脱敏再截断。"""
    reg = ToolRegistry()
    reg.register(ToolEntry(tool=_primary_mcp_search, source="mcp", server_name="srv1"))
    journal = _FakeJournal()
    mw = McpAuditMiddleware(reg)

    # 1) JSON 键值凭据（带引号）
    kv_req = _FakeRequest(
        {
            "name": "primary_mcp_search",
            "id": "call_json_kv",
            "args": {
                "api_key": "MyCustomApiKey99",
                "password": "MyDbPassword88",
                "token": "MyRawToken77",
                "secret": "MySecretVal66",
            },
        },
        _FakeRuntime(journal),
    )

    async def _ok(_req):
        return ToolMessage(content="ok", tool_call_id="call_json_kv")

    asyncio.run(mw.awrap_tool_call(kv_req, _ok))
    kv_summary = journal.events[-1]["payload"]["args_summary"]
    for leaked in ("MyCustomApiKey99", "MyDbPassword88", "MyRawToken77", "MySecretVal66"):
        assert leaked not in kv_summary, f"JSON arg secret leaked: {leaked!r} in {kv_summary!r}"
    assert "[REDACTED]" in kv_summary

    # 2) 密钥正好跨越 200 字符截断边界：先脱敏再截断，前缀半截也不得残留
    boundary_secret = "sk-proj-LongBoundarySecret1234567890"
    long_req = _FakeRequest(
        {
            "name": "primary_mcp_search",
            "id": "call_long_boundary",
            "args": {"query": ("x" * 170) + " " + boundary_secret},
        },
        _FakeRuntime(journal),
    )
    asyncio.run(mw.awrap_tool_call(long_req, _ok))
    long_summary = journal.events[-1]["payload"]["args_summary"]
    assert "LongBoundary" not in long_summary
    assert "sk-proj-" not in long_summary
    assert "[REDACTED]" in long_summary
