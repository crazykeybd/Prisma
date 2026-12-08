"""Resolve user ``@file`` references for the AI assistant.

References are restricted to supported files inside the active project.  The
resolver returns metadata and a bounded preview for the UI and for model
prompts; it never writes files.
"""

from __future__ import annotations

import hashlib
import mimetypes
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree
from typing import Any

from common.util_prisma import resolve_path


MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_PREVIEW_CHARS = 12000
MAX_DOCX_PARAGRAPHS = 320
MAX_XLSX_ROWS = 40
MAX_XLSX_COLUMNS = 24
TEXT_SUFFIXES = frozenset({
    ".txt", ".md", ".markdown", ".json", ".jsonl", ".yaml", ".yml",
    ".csv", ".tsv", ".log", ".ini", ".cfg", ".conf", ".toml", ".xml",
    ".html", ".htm", ".css", ".js", ".ts", ".py", ".sh", ".ps1", ".bat",
    ".inp", ".dat", ".out", ".lst",
})
DOCX_SUFFIXES = frozenset({".docx"})
XLSX_SUFFIXES = frozenset({".xlsx", ".xlsm"})
WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
CONTEXT_CATEGORIES = (
    {
        "id": "inputs",
        "label": "输入卡",
        "description": "测试输入、参数卡和原始输入数据",
    },
    {
        "id": "scripts",
        "label": "剧本与用例",
        "description": "测试剧本、用例和生成的脚本",
    },
    {
        "id": "results",
        "label": "结果",
        "description": "运行结果、对比表和输出数据",
    },
    {
        "id": "configs",
        "label": "配置与快照",
        "description": "项目配置、执行参数和配置快照",
    },
    {
        "id": "logs",
        "label": "日志",
        "description": "执行日志、求解器输出和诊断记录",
    },
    {
        "id": "reports",
        "label": "报告与基线",
        "description": "测试报告、基线和汇总材料",
    },
    {
        "id": "docs",
        "label": "规范与文档",
        "description": "需求、说明、规范和支持文档",
    },
    {
        "id": "other",
        "label": "其他",
        "description": "暂未归入测试领域分类的项目文件",
    },
)
CATEGORY_IDS = frozenset(item["id"] for item in CONTEXT_CATEGORIES)
_CATEGORY_LABELS = {
    item["id"]: item["label"] for item in CONTEXT_CATEGORIES
}
_CATEGORY_SUFFIXES = {
    "inputs": frozenset({".i", ".inp", ".dat"}),
    "scripts": frozenset({
        ".py", ".js", ".ts", ".ps1", ".sh", ".bat", ".cmd",
    }),
    "results": frozenset({".xlsx", ".xlsm", ".csv", ".tsv"}),
    "configs": frozenset({
        ".json", ".jsonl", ".yaml", ".yml", ".toml", ".ini",
        ".cfg", ".conf",
    }),
    "logs": frozenset({".log", ".lst", ".out", ".trace"}),
    "reports": frozenset({".html", ".htm", ".pdf"}),
    "docs": frozenset({
        ".md", ".markdown", ".docx", ".txt", ".rst",
    }),
}
_CATEGORY_DIRECTORIES = {
    "inputs": frozenset({"input", "inputs"}),
    "scripts": frozenset({
        "script", "scripts", "case", "cases", "test_case", "test_cases",
        "tests", "generated",
    }),
    "results": frozenset({
        "result", "results", "output", "outputs", "run", "runs",
    }),
    "configs": frozenset({
        "config", "configs", "configuration", "snapshot", "snapshots",
        "settings",
    }),
    "logs": frozenset({"log", "logs", "trace", "traces"}),
    "reports": frozenset({
        "report", "reports", "baseline", "baselines", "summary",
    }),
    "docs": frozenset({
        "doc", "docs", "document", "documents", "requirement",
        "requirements", "spec", "specs", "manual",
    }),
}


class ContextReferenceError(ValueError):
    def __init__(
        self,
        message: str,
        *,
        code: str = "invalid_context_reference",
        status_code: int = 400,
    ):
        super().__init__(message)
        self.code = code
        self.status_code = status_code

    def to_dict(self) -> dict:
        return {"ok": False, "error": str(self), "code": self.code}


def _relative(root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError as exc:
        raise ContextReferenceError(
            "引用文件必须位于当前项目内",
            code="reference_outside_project",
            status_code=403,
        ) from exc


def _utc_timestamp(value: float) -> str:
    return datetime.fromtimestamp(
        value,
        tz=timezone.utc,
    ).replace(microsecond=0).isoformat()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def normalize_category(value: Any) -> str:
    category = str(value or "").strip().lower()
    if category and category not in CATEGORY_IDS:
        raise ContextReferenceError(
            f"未知上下文分类: {category}",
            code="invalid_context_category",
        )
    return category


def context_categories() -> list[dict[str, str]]:
    return [dict(item) for item in CONTEXT_CATEGORIES]


def classify_reference(relative_path: str) -> str:
    path = Path(str(relative_path or "").replace("\\", "/"))
    parts = [part.lower() for part in path.parts if part]
    directories = set(parts[:-1])
    name = path.name.lower()
    suffix = path.suffix.lower()

    for category in (
        "inputs",
        "configs",
        "scripts",
        "results",
        "logs",
        "reports",
        "docs",
    ):
        if directories & _CATEGORY_DIRECTORIES[category]:
            return category
        if suffix in _CATEGORY_SUFFIXES.get(category, frozenset()):
            return category
    if name.startswith(("readme", "changelog", "license")):
        return "docs"
    if "snapshot" in name or "config" in name:
        return "configs"
    if "baseline" in name:
        return "reports"
    if "result" in name:
        return "results"
    if "report" in name:
        return "reports"
    if "test" in name:
        return "scripts"
    return "other"


def category_label(category: str) -> str:
    return _CATEGORY_LABELS.get(category, _CATEGORY_LABELS["other"])


def _is_visible_project_file(root: Path, path: Path) -> bool:
    try:
        relative = path.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return bool(relative.parts) and not any(
        part.startswith(".") or part in {"__pycache__", "node_modules"}
        for part in relative.parts
    )


def _is_text_file(path: Path) -> bool:
    suffix = path.suffix.lower()
    if suffix in TEXT_SUFFIXES:
        return True
    if suffix in DOCX_SUFFIXES or suffix in XLSX_SUFFIXES:
        return False
    mime, _ = mimetypes.guess_type(path.name)
    return bool(mime and mime.startswith("text/"))


def _docx_preview(path: Path) -> str:
    with zipfile.ZipFile(path) as archive:
        root = ElementTree.fromstring(archive.read("word/document.xml"))
    paragraphs: list[str] = []
    for paragraph in root.iter(f"{WORD_NS}p"):
        parts = [
            node.text or ""
            for node in paragraph.iter(f"{WORD_NS}t")
        ]
        text = "".join(parts).strip()
        if text:
            paragraphs.append(text)
        if len(paragraphs) >= MAX_DOCX_PARAGRAPHS:
            break
    return "\n".join(paragraphs)


def _xlsx_preview(path: Path) -> str:
    from openpyxl import load_workbook

    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        blocks: list[str] = []
        for sheet in workbook.worksheets:
            rows: list[str] = []
            for row in sheet.iter_rows(
                max_row=MAX_XLSX_ROWS,
                max_col=MAX_XLSX_COLUMNS,
                values_only=True,
            ):
                values = ["" if value is None else str(value) for value in row]
                while values and not values[-1]:
                    values.pop()
                if values:
                    rows.append("\t".join(values))
            blocks.append(
                f"[工作表: {sheet.title}]\n" +
                ("\n".join(rows) if rows else "(空工作表)")
            )
        return "\n\n".join(blocks)
    finally:
        workbook.close()


def _preview_text(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in DOCX_SUFFIXES:
        return _docx_preview(path)
    if suffix in XLSX_SUFFIXES:
        return _xlsx_preview(path)
    return path.read_text(encoding="utf-8", errors="replace")


def resolve_reference(raw: str, root: Path) -> dict[str, Any]:
    value = str(raw or "").strip()
    if not value.startswith("@"):
        raise ContextReferenceError(
            "引用必须以 @ 开头",
            code="reference_missing_prefix",
        )
    value = value[1:].strip().strip("<>\"'")
    if not value:
        raise ContextReferenceError(
            "请填写引用文件路径",
            code="reference_empty",
        )
    path = resolve_path(value, root).resolve()
    relative = _relative(root, path)
    if not path.is_file():
        raise ContextReferenceError(
            f"引用文件不存在: {relative}",
            code="reference_not_found",
            status_code=404,
        )
    stat = path.stat()
    size = stat.st_size
    if size > MAX_FILE_BYTES:
        raise ContextReferenceError(
            "引用文件超过 2 MB，请缩小范围后再引用",
            code="reference_too_large",
            status_code=413,
        )
    category = classify_reference(relative)
    fingerprint = _sha256_file(path)
    common = {
        "ok": True,
        "query": str(raw or "").strip(),
        "path": relative,
        "name": path.name,
        "category": category,
        "category_label": category_label(category),
        "size": size,
        "sha256": fingerprint,
        "modified_at": _utc_timestamp(stat.st_mtime),
    }
    if not _is_text_file(path) and path.suffix.lower() not in {
        *DOCX_SUFFIXES,
        *XLSX_SUFFIXES,
    }:
        return {
            **common,
            "text": "",
            "truncated": False,
            "previewable": False,
            "preview_chars": 0,
            "source_chars": 0,
            "reason": "该文件类型不支持文本预览",
        }
    try:
        text = _preview_text(path)
    except (OSError, UnicodeError, KeyError, ValueError, zipfile.BadZipFile, ElementTree.ParseError) as exc:
        raise ContextReferenceError(
            f"引用文件无法解析: {exc}",
            code="reference_preview_failed",
            status_code=422,
        ) from exc
    preview = text[:MAX_PREVIEW_CHARS]
    truncated = len(text) > MAX_PREVIEW_CHARS
    return {
        **common,
        "text": preview,
        "truncated": truncated,
        "previewable": True,
        "preview_chars": len(preview),
        "source_chars": len(text),
    }


def parse_references(value: str, root: Path) -> list[dict[str, Any]]:
    text = str(value or "")
    references: list[dict[str, Any]] = []
    for token in text.split():
        if not token.startswith("@"):
            continue
        candidate = token.strip().rstrip(",;:，；：）)]】")
        references.append(resolve_reference(candidate, root))
    return references


def search_references(
    root: Path,
    query: str = "",
    limit: int = 50,
    category: str = "",
) -> list[dict[str, Any]]:
    root = root.resolve()
    needle = str(query or "").strip().lower().lstrip("@")
    count = max(1, min(int(limit or 50), 200))
    category_id = normalize_category(category)
    results: list[dict[str, Any]] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        if not _is_visible_project_file(root, path):
            continue
        relative = _relative(root, path)
        item_category = classify_reference(relative)
        if category_id and item_category != category_id:
            continue
        if needle and needle not in relative.lower():
            continue
        results.append({
            "path": relative,
            "name": path.name,
            "category": item_category,
            "category_label": category_label(item_category),
            "size": path.stat().st_size,
            "previewable": _is_text_file(path)
            or path.suffix.lower() in {*DOCX_SUFFIXES, *XLSX_SUFFIXES},
        })
    return sorted(
        results,
        key=lambda item: (item["category"], item["path"].lower()),
    )[:count]
