"""Process-local BYOK settings for the AI assistant.

The API key is deliberately kept in memory only.  It is never written to the
project, returned by a settings endpoint, or included in public capability
payloads.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from threading import RLock
from urllib.parse import urlparse

from ai.config import AIConfig


class BYOKError(ValueError):
    def __init__(
        self,
        message: str,
        *,
        code: str = "invalid_byok_settings",
        status_code: int = 400,
    ):
        super().__init__(message)
        self.code = code
        self.status_code = status_code

    def to_dict(self) -> dict:
        return {
            "ok": False,
            "error": str(self),
            "code": self.code,
        }


@dataclass(frozen=True)
class BYOKSettings:
    base_url: str
    model: str
    api_key: str = field(default="", repr=False, compare=False)
    timeout_sec: int = 60

    @property
    def insecure_transport(self) -> bool:
        return urlparse(self.base_url).scheme.lower() == "http"

    def public_dict(self) -> dict:
        return {
            "configured": True,
            "provider": "openai_compatible",
            "base_url": self.base_url,
            "model": self.model,
            "api_key_configured": bool(self.api_key),
            "timeout_sec": self.timeout_sec,
            "credential_storage": "process_memory",
            "persisted": False,
            "insecure_transport": self.insecure_transport,
        }


_LOCK = RLock()
_SETTINGS: BYOKSettings | None = None


def _normalize_base_url(value) -> str:
    text = str(value or "").strip().rstrip("/")
    if not text:
        raise BYOKError("请填写模型接口地址", code="base_url_required")
    if any(char.isspace() for char in text):
        raise BYOKError("模型接口地址不能包含空白字符", code="invalid_base_url")
    parsed = urlparse(text)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise BYOKError(
            "模型接口地址必须是有效的 http:// 或 https:// 地址",
            code="invalid_base_url",
        )
    if parsed.username or parsed.password:
        raise BYOKError(
            "模型接口地址不能包含用户名或密码",
            code="invalid_base_url",
        )
    if parsed.query or parsed.fragment:
        raise BYOKError(
            "模型接口地址不能包含查询参数或片段",
            code="invalid_base_url",
        )
    return text


def _normalize_model(value) -> str:
    text = str(value or "").strip()
    if not text:
        raise BYOKError("请填写模型名称", code="model_required")
    if len(text) > 200 or any(ord(char) < 32 for char in text):
        raise BYOKError("模型名称格式无效", code="invalid_model")
    return text


def _normalize_api_key(value) -> str:
    text = str(value or "").strip()
    if len(text) > 20000:
        raise BYOKError("API 密钥长度超出限制", code="invalid_api_key")
    if any(ord(char) < 32 for char in text):
        raise BYOKError("API 密钥不能包含换行或控制字符", code="invalid_api_key")
    return text


def _normalize_timeout(value) -> int:
    try:
        timeout = int(value)
    except (TypeError, ValueError) as exc:
        raise BYOKError("连接超时必须是整数秒", code="invalid_timeout") from exc
    if timeout < 5 or timeout > 300:
        raise BYOKError("连接超时必须在 5 到 300 秒之间", code="invalid_timeout")
    return timeout


def normalize_settings(
    *,
    base_url,
    model,
    api_key="",
    timeout_sec=60,
) -> BYOKSettings:
    return BYOKSettings(
        base_url=_normalize_base_url(base_url),
        model=_normalize_model(model),
        api_key=_normalize_api_key(api_key),
        timeout_sec=_normalize_timeout(timeout_sec),
    )


def _resolved_api_key(
    api_key,
    *,
    keep_existing_key: bool,
) -> str:
    key = _normalize_api_key(api_key)
    if key or not keep_existing_key:
        return key
    with _LOCK:
        existing = _SETTINGS
    return existing.api_key if existing is not None else ""


def set_byok(
    *,
    base_url,
    model,
    api_key="",
    timeout_sec=60,
    keep_existing_key: bool = True,
) -> dict:
    global _SETTINGS
    with _LOCK:
        key = _resolved_api_key(
            api_key,
            keep_existing_key=keep_existing_key,
        )
        _SETTINGS = normalize_settings(
            base_url=base_url,
            model=model,
            api_key=key,
            timeout_sec=timeout_sec,
        )
        return _SETTINGS.public_dict()


def get_byok() -> BYOKSettings | None:
    with _LOCK:
        return _SETTINGS


def get_byok_public() -> dict:
    with _LOCK:
        if _SETTINGS is None:
            return {
                "configured": False,
                "provider": "rule_based",
                "base_url": "",
                "model": "",
                "api_key_configured": False,
                "timeout_sec": 60,
                "credential_storage": "process_memory",
                "persisted": False,
                "insecure_transport": False,
            }
        return _SETTINGS.public_dict()


def clear_byok() -> dict:
    global _SETTINGS
    with _LOCK:
        _SETTINGS = None
    return get_byok_public()


def build_test_config(
    *,
    base_url,
    model,
    api_key="",
    timeout_sec=60,
    keep_existing_key: bool = True,
) -> AIConfig:
    """Build a one-off provider config without changing saved BYOK settings."""

    settings = normalize_settings(
        base_url=base_url,
        model=model,
        api_key=_resolved_api_key(
            api_key,
            keep_existing_key=keep_existing_key,
        ),
        timeout_sec=timeout_sec,
    )
    return AIConfig(
        provider="openai_compatible",
        base_url=settings.base_url,
        model=settings.model,
        api_key_value=settings.api_key,
        timeout_sec=settings.timeout_sec,
    )


def apply_runtime_override(config: AIConfig) -> AIConfig:
    with _LOCK:
        settings = _SETTINGS
    if settings is None:
        return config
    return replace(
        config,
        provider="openai_compatible",
        base_url=settings.base_url,
        model=settings.model,
        api_key_value=settings.api_key,
        timeout_sec=settings.timeout_sec,
    )
