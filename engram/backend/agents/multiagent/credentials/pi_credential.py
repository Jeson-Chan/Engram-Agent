"""PiCredentialProvider — 双轨凭证解析（决策 3：独立 config 优先 + env 兜底 + 主模型零配置复用）。

设计（spec.md PiCredentialProvider Requirement + design_docs/46 §10.3.4）:
- 双轨凭证解析：config 优先 + env 兜底
- 国内 provider 优先（DeepSeek/Kimi/MiniMax/Xiaomi 靠前，便宜优先）
- pi CLI 可执行 + 任意 API key 即可用（不强制 auth.json 文件存在）
- 支持独立 Base URL / Model / CUSTOM_* / QWEN_* / ZHIPU_* 零配置复用
- 凭证缺失返 None（specialist 标 disabled）
- 凭证不写 ThreadState（INV#8）
"""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from engram.backend.agents.multiagent.credential_provider import Credential
from engram.backend.agents.multiagent.installer.pi_installer import resolve_executable

_DEFAULT_MODELS: dict[str, str] = {
    "deepseek": "deepseek-chat",
    "openai": "gpt-4o",
    "anthropic": "claude-sonnet-4-5",
    "google": "gemini-2.5-flash",
    "kimi-coding": "kimi-for-coding",
    "minimax": "MiniMax-M2.5",
    "openrouter": "openai/gpt-4o",
    "groq": "llama-3.3-70b-versatile",
    "xai": "grok-3",
    "mistral": "mistral-large-latest",
}


@dataclass(frozen=True)
class PiCredential(Credential):
    """Pi agent 凭证（kind="pi"）。

    provider: 用户偏好的 provider（anthropic/deepseek/kimi/engram-custom/...）
    api_key: 直接 API key（可选）
    auth_file: ~/.pi/agent/auth.json 路径（auth.json 兜底时填）
    model: 解析后的默认或显式模型 ID
    base_url: 自定义或 OpenAI 兼容端点 Base URL
    api: 协议适配器名（自定义端点默认 "openai-completions"）
    is_custom_endpoint: 是否需要通过受管 models.json 注入自定义端点
    """

    kind: str = "pi"
    provider: str | None = None
    api_key: str | None = None
    auth_file: str | None = None
    model: str | None = None
    base_url: str | None = None
    api: str | None = None
    is_custom_endpoint: bool = False


class PiCredentialProvider:
    """双轨凭证解析：独立 config 优先 + env 兜底 + 主模型零配置复用（决策 3）。"""

    def __init__(
        self,
        config_provider: str | None = None,
        config_api_key: str | None = None,
        config_base_url: str | None = None,
        config_model: str | None = None,
    ) -> None:
        self._config_provider = (config_provider or "").strip() or None
        self._config_api_key = (config_api_key or "").strip() or None
        self._config_base_url = (config_base_url or "").strip() or None
        self._config_model = (config_model or "").strip() or None

    def get_credential(self) -> PiCredential | None:
        # 0. 检测 pi CLI 是否可执行（必须传本模块 shutil.which 以兼容测试 patch）
        if not self._is_pi_installed():
            return None

        # 1. 显式独立配置（config_api_key / config_provider / config_base_url / config_model）
        if self._config_base_url or self._config_provider == "custom":
            api_key = self._config_api_key or (os.getenv("CUSTOM_API_KEY") or "").strip()
            if not api_key and self._config_provider and self._config_provider != "custom":
                env_var = self._provider_env_map().get(self._config_provider)
                if env_var:
                    api_key = (os.getenv(env_var) or "").strip()
            base_url: str | None = (
                self._config_base_url or (os.getenv("CUSTOM_BASE_URL") or "").strip()
            )
            model: str | None = self._config_model or (os.getenv("CUSTOM_MODEL") or "").strip()
            if api_key and base_url and model:
                return PiCredential(
                    provider="engram-custom",
                    api_key=api_key,
                    model=model,
                    base_url=base_url,
                    api="openai-completions",
                    is_custom_endpoint=True,
                )

        if self._config_api_key and self._config_provider != "custom":
            provider = self._config_provider or "anthropic"
            model = self._config_model or _DEFAULT_MODELS.get(provider)
            return PiCredential(
                provider=provider,
                api_key=self._config_api_key,
                model=model,
            )

        if self._config_provider and self._config_provider != "custom":
            env_var = self._provider_env_map().get(self._config_provider)
            if env_var:
                key = (os.getenv(env_var) or "").strip()
                if key:
                    prefix = env_var.removesuffix("_API_KEY")
                    model = (
                        self._config_model
                        or (os.getenv(f"{prefix}_MODEL") or "").strip()
                        or _DEFAULT_MODELS.get(self._config_provider)
                    )
                    base_url = (os.getenv(f"{prefix}_BASE_URL") or "").strip() or None
                    return PiCredential(
                        provider=self._config_provider,
                        api_key=key,
                        model=model,
                        base_url=base_url,
                    )

        # 2. 遍历所有标准 provider env var（国内 provider 优先顺序）
        for provider, env_var in self._provider_env_map().items():
            key = (os.getenv(env_var) or "").strip()
            if key:
                prefix = env_var.removesuffix("_API_KEY")
                model = (
                    self._config_model
                    or (os.getenv(f"{prefix}_MODEL") or "").strip()
                    or _DEFAULT_MODELS.get(provider)
                )
                base_url = (os.getenv(f"{prefix}_BASE_URL") or "").strip() or None
                return PiCredential(
                    provider=provider,
                    api_key=key,
                    model=model,
                    base_url=base_url,
                )

        # 3. auth.json 文件（~/.pi/agent/auth.json）
        auth_path = self._resolve_auth_path()
        if auth_path and auth_path.exists():
            return PiCredential(auth_file=str(auth_path))

        # 4. 零配置 Engram 主模型端点兜底（CUSTOM_* / QWEN_* / ZHIPU_*）
        custom_key = (os.getenv("CUSTOM_API_KEY") or "").strip()
        custom_url = (os.getenv("CUSTOM_BASE_URL") or "").strip()
        custom_model = (os.getenv("CUSTOM_MODEL") or "").strip()
        if custom_key and custom_url and custom_model:
            return PiCredential(
                provider="engram-custom",
                api_key=custom_key,
                base_url=custom_url,
                model=self._config_model or custom_model,
                api="openai-completions",
                is_custom_endpoint=True,
            )

        qwen_key = (os.getenv("QWEN_API_KEY") or "").strip()
        if qwen_key:
            qwen_url = (
                os.getenv("QWEN_BASE_URL") or ""
            ).strip() or "https://dashscope.aliyuncs.com/compatible-mode/v1"
            qwen_model = (
                self._config_model
                or (os.getenv("QWEN_MODEL") or "").strip()
                or "qwen-plus"
            )
            return PiCredential(
                provider="engram-custom",
                api_key=qwen_key,
                base_url=qwen_url,
                model=qwen_model,
                api="openai-completions",
                is_custom_endpoint=True,
            )

        zhipu_key = (os.getenv("ZHIPU_API_KEY") or "").strip()
        if zhipu_key:
            zhipu_url = (
                os.getenv("ZHIPU_BASE_URL") or ""
            ).strip() or "https://open.bigmodel.cn/api/paas/v4"
            zhipu_model = (
                self._config_model
                or (os.getenv("ZHIPU_MODEL") or "").strip()
                or "glm-4-plus"
            )
            return PiCredential(
                provider="engram-custom",
                api_key=zhipu_key,
                base_url=zhipu_url,
                model=zhipu_model,
                api="openai-completions",
                is_custom_endpoint=True,
            )

        return None

    def _is_pi_installed(self) -> bool:
        """检测 pi CLI 是否在 PATH（Windows `.cmd` 优先）。"""
        return resolve_executable("pi", shutil.which) is not None

    def _resolve_auth_path(self) -> Path | None:
        """~/.pi/agent/auth.json 路径（支持 PI_CODING_AGENT_DIR 覆盖）。"""
        configured = os.getenv("PI_CODING_AGENT_DIR")
        if configured:
            return Path(configured) / "auth.json"
        return Path.home() / ".pi" / "agent" / "auth.json"

    def _provider_env_map(self) -> dict[str, str]:
        """Pi 支持的 provider → env var 映射（国内优先顺序，决策 3）。"""
        return {
            # 国内 provider（便宜优先）
            "deepseek": "DEEPSEEK_API_KEY",
            "kimi-coding": "KIMI_API_KEY",
            "minimax": "MINIMAX_API_KEY",
            "xiaomi": "XIAOMI_API_KEY",
            "zai": "ZAI_API_KEY",
            # 国外大厂
            "anthropic": "ANTHROPIC_API_KEY",
            "openai": "OPENAI_API_KEY",
            "google": "GEMINI_API_KEY",
            # 聚合/其他
            "openrouter": "OPENROUTER_API_KEY",
            "groq": "GROQ_API_KEY",
            "xai": "XAI_API_KEY",
            "mistral": "MISTRAL_API_KEY",
            "together": "TOGETHER_API_KEY",
        }
