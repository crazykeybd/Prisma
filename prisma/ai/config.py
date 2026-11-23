"""AI gateway configuration.

Secrets come from a process-local BYOK setting or an environment variable.
The YAML file stores endpoint and model selection only.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from common.util_prisma import ROOT


DEFAULT_CONFIG_PATH = ROOT / "config" / "ai.yaml"


@dataclass(frozen=True)
class AIConfig:
    provider: str = "auto"
    base_url: str = ""
    model: str = ""
    api_key_env: str = "PRISMA_AI_API_KEY"
    api_key_value: str = field(default="", repr=False, compare=False)
    timeout_sec: int = 60
    max_file_bytes: int = 5 * 1024 * 1024
    max_candidates: int = 80
    max_edits: int = 30
    config_path: str = ""

    @property
    def active_provider(self) -> str:
        if self.provider in {"rule_based", "openai_compatible"}:
            return self.provider
        return (
            "openai_compatible"
            if self.base_url and self.model
            else "rule_based"
        )

    @property
    def api_key(self) -> str:
        if self.api_key_value:
            return self.api_key_value.strip()
        return os.environ.get(self.api_key_env, "").strip()

    @property
    def credential_source(self) -> str:
        if self.api_key_value:
            return "byok"
        if os.environ.get(self.api_key_env, "").strip():
            return "environment"
        return "none"

    @property
    def model_ready(self) -> bool:
        return bool(
            self.active_provider == "openai_compatible"
            and self.base_url
            and self.model
        )

    def public_dict(self) -> dict:
        return {
            "provider": self.active_provider,
            "configured_provider": self.provider,
            "model": self.model,
            "base_url": self.base_url,
            "api_key_configured": bool(self.api_key),
            "credential_source": self.credential_source,
            "model_ready": self.model_ready,
            "config_path": self.config_path,
            "limits": {
                "max_file_bytes": self.max_file_bytes,
                "max_candidates": self.max_candidates,
                "max_edits": self.max_edits,
            },
        }


def _read_yaml(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return {}
    return payload if isinstance(payload, dict) else {}


def load_ai_config(path: str | Path | None = None) -> AIConfig:
    config_path = Path(path or os.environ.get("PRISMA_AI_CONFIG") or DEFAULT_CONFIG_PATH)
    payload = _read_yaml(config_path)

    provider = str(
        os.environ.get("PRISMA_AI_PROVIDER")
        or payload.get("provider")
        or "auto"
    ).strip().lower()
    if provider not in {"auto", "rule_based", "openai_compatible"}:
        provider = "auto"

    def integer(name: str, default: int, minimum: int = 1) -> int:
        raw = os.environ.get(f"PRISMA_AI_{name.upper()}") or payload.get(name)
        try:
            return max(minimum, int(raw))
        except (TypeError, ValueError):
            return default

    config = AIConfig(
        provider=provider,
        base_url=str(
            os.environ.get("PRISMA_AI_BASE_URL")
            or payload.get("base_url")
            or ""
        ).strip().rstrip("/"),
        model=str(
            os.environ.get("PRISMA_AI_MODEL")
            or payload.get("model")
            or ""
        ).strip(),
        api_key_env=str(
            os.environ.get("PRISMA_AI_API_KEY_ENV")
            or payload.get("api_key_env")
            or "PRISMA_AI_API_KEY"
        ).strip(),
        timeout_sec=integer("timeout_sec", 60),
        max_file_bytes=integer("max_file_bytes", 5 * 1024 * 1024),
        max_candidates=integer("max_candidates", 80),
        max_edits=integer("max_edits", 30),
        config_path=str(config_path),
    )
    from ai.byok import apply_runtime_override

    return apply_runtime_override(config)
