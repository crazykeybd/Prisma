"""Process-local BYOK settings for the AI assistant.

Connection definitions are stored in the application config folder, while API
keys are deliberately kept in memory only.  Keys are never returned by a
settings endpoint or included in public capability payloads.  The active saved
connection is restored after an application restart; its key must be re-entered
only when the provider requires one.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import urllib.error
import urllib.request
from typing import Any
from dataclasses import dataclass, field, replace
from pathlib import Path
from threading import RLock
from urllib.parse import urlparse

from ai.config import AIConfig
from common.util_prisma import ROOT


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


CONNECTION_ID_RE = re.compile(r"^[^\s/\\][^\x00-\x1f/\\]{0,79}$")
CONNECTIONS_PATH = ROOT / "config" / "ai_connections.json"
MAX_CONNECTIONS = 50
MIN_TIMEOUT_SEC = 5
MAX_TIMEOUT_SEC = 3600


@dataclass(frozen=True)
class StoredConnection:
    id: str
    name: str
    base_url: str
    model: str
    timeout_sec: int = 60

    def public_dict(self, *, api_key_configured: bool, active: bool) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "base_url": self.base_url,
            "model": self.model,
            "timeout_sec": self.timeout_sec,
            "api_key_configured": bool(api_key_configured),
            "active": bool(active),
            "configured": True,
            "provider": "openai_compatible",
            "insecure_transport": urlparse(self.base_url).scheme.lower() == "http",
        }


_LOCK = RLock()
_SETTINGS: BYOKSettings | None = None
_CONNECTIONS: dict[str, StoredConnection] = {}
_KEYS: dict[str, str] = {}
_ACTIVE_CONNECTION_ID = ""


def _normalize_connection_id(value) -> str:
    text = str(value or "").strip()
    if text and not CONNECTION_ID_RE.fullmatch(text):
        raise BYOKError("连接标识格式无效", code="invalid_connection_id")
    return text


def _normalize_connection_name(value) -> str:
    text = str(value or "").strip()
    if not text:
        raise BYOKError("请填写连接名称", code="connection_name_required")
    if len(text) > 80:
        raise BYOKError("连接名称不能超过 80 个字符", code="invalid_connection_name")
    return text


def _slugify(value: str) -> str:
    result = "".join(char.lower() if char.isalnum() else "-" for char in value).strip("-")
    result = "-".join(part for part in result.split("-") if part)
    return result[:60] or "connection"


def _load_connections() -> None:
    global _CONNECTIONS, _ACTIVE_CONNECTION_ID, _SETTINGS
    if not CONNECTIONS_PATH.is_file():
        _CONNECTIONS = {}
        _ACTIVE_CONNECTION_ID = ""
        return
    try:
        payload = json.loads(CONNECTIONS_PATH.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise BYOKError(
            f"模型连接配置无法读取: {exc}", code="connections_read_failed"
        ) from exc
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        raise BYOKError("模型连接配置格式无效", code="invalid_connections_file")
    items = payload.get("connections")
    active = str(payload.get("active_id") or "").strip()
    if not isinstance(items, list):
        raise BYOKError("模型连接列表格式无效", code="invalid_connections_file")
    loaded: dict[str, StoredConnection] = {}
    for item in items:
        if not isinstance(item, dict):
            raise BYOKError("模型连接项格式无效", code="invalid_connections_file")
        connection_id = _normalize_connection_id(item.get("id"))
        if not connection_id or connection_id in loaded:
            raise BYOKError("模型连接标识重复或为空", code="invalid_connections_file")
        loaded[connection_id] = StoredConnection(
            id=connection_id,
            name=_normalize_connection_name(item.get("name")),
            base_url=_normalize_base_url(item.get("base_url")),
            model=_normalize_model(item.get("model")),
            timeout_sec=_normalize_timeout(item.get("timeout_sec", 60)),
        )
    if active and active not in loaded:
        active = ""
    _CONNECTIONS = loaded
    _ACTIVE_CONNECTION_ID = active
    if _SETTINGS is None and active:
        connection = loaded[active]
        _SETTINGS = BYOKSettings(
            base_url=connection.base_url,
            model=connection.model,
            api_key=_KEYS.get(active, ""),
            timeout_sec=connection.timeout_sec,
        )


def _atomic_write_connections(payload: dict) -> None:
    CONNECTIONS_PATH.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    fd, temporary_name = tempfile.mkstemp(
        prefix=".ai-connections-", dir=str(CONNECTIONS_PATH.parent)
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, CONNECTIONS_PATH)
    finally:
        temporary.unlink(missing_ok=True)


def _persist_connections() -> None:
    _atomic_write_connections({
        "schema_version": 1,
        "active_id": _ACTIVE_CONNECTION_ID,
        "connections": [
            {
                "id": item.id,
                "name": item.name,
                "base_url": item.base_url,
                "model": item.model,
                "timeout_sec": item.timeout_sec,
            }
            for item in _CONNECTIONS.values()
        ],
    })


def _resolve_runtime(settings: BYOKSettings, connection_id: str = "") -> None:
    global _SETTINGS, _ACTIVE_CONNECTION_ID
    resolved_id = str(connection_id or _ACTIVE_CONNECTION_ID or "").strip()
    if resolved_id and resolved_id in _CONNECTIONS:
        _ACTIVE_CONNECTION_ID = resolved_id
    else:
        resolved_id = ""
    _SETTINGS = settings


def _configured_key(connection_id: str = "") -> str:
    resolved_id = str(connection_id or _ACTIVE_CONNECTION_ID or "").strip()
    return _KEYS.get(resolved_id, "")


def _public_connections() -> list[dict]:
    return [
        item.public_dict(
            api_key_configured=bool(_KEYS.get(item.id)),
            active=item.id == _ACTIVE_CONNECTION_ID,
        )
        for item in _CONNECTIONS.values()
    ]


def connection_store_public() -> dict[str, Any]:
    with _LOCK:
        if not _CONNECTIONS:
            _load_connections()
        settings = _SETTINGS
        return {
            "ok": True,
            "connections": _public_connections(),
            "active_id": _ACTIVE_CONNECTION_ID,
            "settings": settings.public_dict() if settings else get_byok_public(),
            "credential_storage": "process_memory",
            "persisted_fields": ["name", "base_url", "model", "timeout_sec"],
        }


def save_connection(payload, *, keep_existing_key: bool = True) -> dict[str, Any]:
    global _SETTINGS, _ACTIVE_CONNECTION_ID
    if not isinstance(payload, dict):
        raise BYOKError("模型连接必须是 JSON 对象", code="invalid_connection")
    with _LOCK:
        if not _CONNECTIONS:
            _load_connections()
        name = _normalize_connection_name(payload.get("name"))
        connection_id = _normalize_connection_id(payload.get("id")) or _slugify(name)
        if connection_id not in _CONNECTIONS and len(_CONNECTIONS) >= MAX_CONNECTIONS:
            raise BYOKError(
                f"最多保存 {MAX_CONNECTIONS} 个模型连接", code="too_many_connections"
            )
        base_url = _normalize_base_url(payload.get("base_url"))
        model = _normalize_model(payload.get("model"))
        timeout_sec = _normalize_timeout(payload.get("timeout_sec", 60))
        connection = StoredConnection(
            id=connection_id,
            name=name,
            base_url=base_url,
            model=model,
            timeout_sec=timeout_sec,
        )
        key = _normalize_api_key(payload.get("api_key") or "")
        if not key and keep_existing_key:
            key = _KEYS.get(connection_id, "")
        _CONNECTIONS[connection_id] = connection
        _KEYS[connection_id] = key
        _ACTIVE_CONNECTION_ID = connection_id
        _persist_connections()
        _resolve_runtime(
            BYOKSettings(
                base_url=base_url,
                model=model,
                api_key=key,
                timeout_sec=timeout_sec,
            ),
            connection_id,
        )
        return connection_store_public()


def activate_connection(connection_id: str) -> dict[str, Any]:
    with _LOCK:
        if not _CONNECTIONS:
            _load_connections()
        connection_id = _normalize_connection_id(connection_id)
        connection = _CONNECTIONS.get(connection_id)
        if connection is None:
            raise BYOKError("未找到模型连接", code="connection_not_found", status_code=404)
        _ACTIVE_CONNECTION_ID = connection_id
        _persist_connections()
        _resolve_runtime(
            BYOKSettings(
                base_url=connection.base_url,
                model=connection.model,
                api_key=_configured_key(connection_id),
                timeout_sec=connection.timeout_sec,
            ),
            connection_id,
        )
        return connection_store_public()


def delete_connection(connection_id: str) -> dict[str, Any]:
    global _SETTINGS, _ACTIVE_CONNECTION_ID
    with _LOCK:
        if not _CONNECTIONS:
            _load_connections()
        connection_id = _normalize_connection_id(connection_id)
        if connection_id not in _CONNECTIONS:
            raise BYOKError("未找到模型连接", code="connection_not_found", status_code=404)
        del _CONNECTIONS[connection_id]
        _KEYS.pop(connection_id, None)
        if _ACTIVE_CONNECTION_ID == connection_id:
            _ACTIVE_CONNECTION_ID = ""
            _SETTINGS = None
        _persist_connections()
        return connection_store_public()


def clear_all_connections() -> dict[str, Any]:
    global _SETTINGS, _CONNECTIONS, _KEYS, _ACTIVE_CONNECTION_ID
    with _LOCK:
        _CONNECTIONS = {}
        _KEYS = {}
        _ACTIVE_CONNECTION_ID = ""
        _SETTINGS = None
        _persist_connections()
        return connection_store_public()


def _resolve_connection_request(payload, *, keep_existing_key: bool = True):
    if not isinstance(payload, dict):
        raise BYOKError("模型连接必须是 JSON 对象", code="invalid_connection")
    connection_id = _normalize_connection_id(payload.get("id"))
    with _LOCK:
        if not _CONNECTIONS:
            _load_connections()
        key = _normalize_api_key(payload.get("api_key") or "")
        if not key and keep_existing_key:
            key = _KEYS.get(connection_id, "") if connection_id else ""
    return (
        _normalize_base_url(payload.get("base_url")),
        key,
        _normalize_timeout(payload.get("timeout_sec", 60)),
    )


def build_connection_test_config(payload, *, keep_existing_key: bool = True):
    base_url, key, timeout_sec = _resolve_connection_request(
        payload, keep_existing_key=keep_existing_key
    )
    with _LOCK:
        settings = normalize_settings(
            base_url=base_url,
            model=payload.get("model"),
            api_key=key,
            timeout_sec=timeout_sec,
        )
    return AIConfig(
        provider="openai_compatible",
        base_url=settings.base_url,
        model=settings.model,
        api_key_value=settings.api_key,
        timeout_sec=settings.timeout_sec,
    )


def list_models(payload, *, keep_existing_key: bool = True) -> list[str]:
    """Fetch model ids from an OpenAI-compatible ``/models`` endpoint."""

    base_url, api_key, timeout_sec = _resolve_connection_request(
        payload, keep_existing_key=keep_existing_key
    )
    base = base_url.rstrip("/")
    if base.endswith("/chat/completions"):
        base = base[: -len("/chat/completions")]
    url = base.rstrip("/") + "/models"
    request = urllib.request.Request(url, method="GET")
    if api_key:
        request.add_header("Authorization", f"Bearer {api_key}")
    try:
        with urllib.request.urlopen(request, timeout=timeout_sec) as response:
            raw = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
        finally:
            exc.close()
        raise BYOKError(
            f"模型列表接口返回 HTTP {exc.code}: {detail or exc.reason}",
            code="model_list_failed",
            status_code=502,
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise BYOKError(
            f"无法连接模型列表接口: {exc}",
            code="model_list_failed",
            status_code=502,
        ) from exc
    try:
        payload = json.loads(raw)
        items = payload["data"]
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise BYOKError(
            "模型列表响应格式不符合 OpenAI 兼容格式",
            code="model_list_failed",
            status_code=502,
        ) from exc
    if not isinstance(items, list):
        raise BYOKError(
            "模型列表响应格式不符合 OpenAI 兼容格式",
            code="model_list_failed",
            status_code=502,
        )
    result: list[str] = []
    for item in items:
        model_id = item.get("id") if isinstance(item, dict) else ""
        if not isinstance(model_id, str):
            continue
        model_id = model_id.strip()
        if model_id and model_id not in result:
            result.append(model_id)
    if not result:
        raise BYOKError(
            "模型列表为空",
            code="model_list_empty",
            status_code=502,
        )
    return sorted(result, key=str.lower)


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
    if timeout < MIN_TIMEOUT_SEC or timeout > MAX_TIMEOUT_SEC:
        raise BYOKError(
            f"连接超时必须在 {MIN_TIMEOUT_SEC} 到 {MAX_TIMEOUT_SEC} 秒之间",
            code="invalid_timeout",
        )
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
        if not _CONNECTIONS:
            _load_connections()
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
        if not _CONNECTIONS:
            _load_connections()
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
        if not _CONNECTIONS:
            _load_connections()
        if _ACTIVE_CONNECTION_ID:
            _KEYS[_ACTIVE_CONNECTION_ID] = ""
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

    with _LOCK:
        if not _CONNECTIONS:
            _load_connections()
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
        if not _CONNECTIONS:
            _load_connections()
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
