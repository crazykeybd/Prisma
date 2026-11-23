"""Execution context for project-scoped test runs."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


class ContextPathError(ValueError):
    """Raised when a project-scoped path leaves its project boundary."""


def normalize_path(value: str | Path) -> Path:
    """Return a resolved path without the Windows extended-length prefix."""
    resolved = Path(value).expanduser().resolve()
    text = os.fspath(resolved)
    if os.name == "nt":
        if text.startswith("\\\\?\\UNC\\"):
            text = "\\\\" + text[len("\\\\?\\UNC\\") :]
        elif text.startswith("\\\\?\\"):
            text = text[len("\\\\?\\") :]
    return Path(text)


def path_key(value: str | Path) -> str:
    """Return a stable comparison key for a filesystem path."""
    normalized = normalize_path(value)
    return os.path.normcase(os.path.normpath(os.fspath(normalized)))


def path_is_within(value: str | Path, root: str | Path) -> bool:
    """Return whether a path is inside a root, including the root itself."""
    candidate_key = path_key(value)
    root_key = path_key(root)
    try:
        return os.path.commonpath((candidate_key, root_key)) == root_key
    except ValueError:
        return False


@dataclass(frozen=True)
class RunContext:
    """Filesystem and configuration boundary for one project."""

    root: Path
    config_path: Path

    def path(self, *parts: str | Path) -> Path:
        return self.root.joinpath(*parts)

    def resolve(
        self,
        value: str | Path,
        base: str | Path | None = None,
        *,
        label: str = "路径",
    ) -> Path:
        candidate = Path(value)
        if not candidate.is_absolute():
            candidate = Path(base or self.root) / candidate
        candidate = normalize_path(candidate)
        if not path_is_within(candidate, self.root):
            raise ContextPathError(f"{label}必须位于当前项目内")
        return candidate

    def ensure_inside(self, value: str | Path, *, label: str = "路径") -> Path:
        return self.resolve(value, label=label)

