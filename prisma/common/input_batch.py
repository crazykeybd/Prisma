"""批量导入输入卡：扫描、解析预检、哈希去重、归档和导入报告。"""

from __future__ import annotations

import csv
import hashlib
import json
import re
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

from common.input_deck_parser import parse_input_file


INPUT_EXTENSIONS = frozenset(
    {".i", ".inp", ".txt", ".dat", ".relap", ".deck", ".json"}
)
MANIFEST_EXTENSIONS = frozenset({".csv", ".xlsx"})
MAX_INPUT_BYTES = 20 * 1024 * 1024
MAX_BATCH_FILES = 200

_BAD_NAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_BATCH_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,90}$")
_CHECK_SPLIT = re.compile(r"[\n;；]+")
_WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL", "COM1", "COM2", "COM3", "COM4", "COM5",
     "COM6", "COM7", "COM8", "COM9", "LPT1", "LPT2", "LPT3", "LPT4",
     "LPT5", "LPT6", "LPT7", "LPT8", "LPT9"}
)


class InputBatchError(ValueError):
    """批量导入参数或文件状态不合法。"""


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _safe_component(value: str) -> str:
    text = _BAD_NAME_CHARS.sub("_", _text(value)).strip().strip(".")
    if text.split(".", 1)[0].upper() in _WINDOWS_RESERVED:
        text = "_" + text
    return text or "input"


def normalize_relative_name(value: str) -> str:
    """清洗相对路径中的每个文件名，拒绝绝对路径和 ..。"""
    text = _text(value).replace("\\", "/").strip("/")
    if not text:
        raise InputBatchError("输入卡相对路径不能为空")
    raw = Path(text)
    if raw.is_absolute() or ":" in text or ".." in raw.parts:
        raise InputBatchError("输入卡相对路径不能是绝对路径或包含 ..")
    parts = [_safe_component(part) for part in raw.parts if part not in ("", ".")]
    if not parts:
        raise InputBatchError("输入卡相对路径不能为空")
    return "/".join(parts)


def file_hash(path: Path) -> str:
    """计算文件 SHA-256。"""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _manifest_key(value: Any) -> str:
    return (
        _text(value)
        .casefold()
        .replace("\\", "/")
        .replace(" ", "")
        .replace("-", "_")
    )


def _manifest_enabled(value: Any) -> bool:
    if value is None or _text(value) == "":
        return True
    return _text(value).casefold() not in {
        "0", "false", "no", "off", "否", "禁用", "不启用",
    }


def _manifest_rows(path: Path) -> list[list[Any]]:
    suffix = path.suffix.lower()
    if suffix == ".xlsx":
        wb = load_workbook(path, data_only=True, read_only=True)
        try:
            ws = wb.active
            return [list(row) for row in ws.iter_rows(values_only=True)]
        finally:
            wb.close()
    if suffix == ".csv":
        for encoding in ("utf-8-sig", "gbk"):
            try:
                with path.open("r", encoding=encoding, newline="") as handle:
                    return [row for row in csv.reader(handle)]
            except UnicodeDecodeError:
                continue
        raise InputBatchError("CSV 编码无法识别，请使用 UTF-8 或 GBK")
    raise InputBatchError("清单只支持 .csv 或 .xlsx")


def _manifest_checks(row: dict) -> tuple[list[dict], list[str]]:
    checks: list[dict] = []
    warnings: list[str] = []
    seen: set[tuple[str, str]] = set()

    def add(target: Any, value: Any) -> None:
        target_text = _text(target)
        value_text = _text(value)
        if not target_text and not value_text:
            return
        if not target_text:
            warnings.append("检查项缺少关键字")
            return
        if not value_text:
            warnings.append(f"检查项 {target_text} 缺少期望值")
            return
        pair = (target_text, value_text)
        if pair not in seen:
            seen.add(pair)
            checks.append({"target": target_text, "value": value_text})

    add(row.get("keyword"), row.get("expected"))
    raw_checks = _text(row.get("checks"))
    for index, part in enumerate(_CHECK_SPLIT.split(raw_checks), start=1):
        text = part.strip()
        if not text:
            continue
        if "=" not in text:
            warnings.append(f"checks 第 {index} 项缺少 =")
            continue
        target, value = text.split("=", 1)
        add(target, value)
    return checks, warnings


def _manifest_input(
    value: Any, project: Any, manifest_dir: Path
) -> tuple[str, str, Path | None]:
    text = _text(value).replace("\\", "/").strip("/")
    if not text:
        return "", "", None
    root = Path(project.root).resolve()
    inputs_root = (root / "inputs").resolve()
    raw = Path(text).expanduser()
    if raw.is_absolute():
        candidate = raw.resolve()
        try:
            relative = candidate.relative_to(inputs_root)
            return "input_card", relative.as_posix(), candidate
        except ValueError:
            return "source", candidate.name, candidate

    lookup = text[7:] if text.casefold().startswith("inputs/") else text
    project_candidate = (inputs_root / lookup).resolve()
    try:
        project_candidate.relative_to(inputs_root)
    except ValueError as exc:
        raise InputBatchError("清单输入卡路径越界") from exc
    if project_candidate.is_file():
        return "input_card", project_candidate.relative_to(inputs_root).as_posix(), project_candidate

    manifest_candidate = (manifest_dir / text).resolve()
    if manifest_candidate.is_file():
        return "source", manifest_candidate.name, manifest_candidate
    return "", "", None


def parse_batch_manifest(path: Any, project: Any) -> dict:
    """解析 CSV/XLSX 清单，返回可合并到批量建剧表格的条目。"""
    manifest_path = Path(path).expanduser().resolve()
    if not manifest_path.is_file():
        raise InputBatchError(f"清单文件不存在: {manifest_path}")
    if manifest_path.suffix.lower() not in MANIFEST_EXTENSIONS:
        raise InputBatchError("清单只支持 .csv 或 .xlsx")
    rows = _manifest_rows(manifest_path)
    if not rows:
        raise InputBatchError("清单为空")

    aliases = {
        "input_card": {"input_card", "input", "card", "输入卡", "输入卡路径", "文件", "文件名"},
        "source": {"source", "source_path", "源文件", "源路径", "绝对路径"},
        "relative_name": {"relative_name", "相对路径", "归档名", "目标文件名"},
        "case_no": {"case_no", "case", "用例编号", "编号"},
        "enabled": {"enabled", "启用", "是否启用"},
        "keyword": {"keyword", "target", "检查关键字", "关键字"},
        "expected": {"expected", "value", "期望值", "预期值"},
        "checks": {"checks", "检查项", "检查项列表"},
    }
    normalized_aliases = {
        _manifest_key(alias): key
        for key, values in aliases.items()
        for alias in values
    }
    headers = [_manifest_key(value) for value in rows[0]]
    mapping = {
        index: normalized_aliases[header]
        for index, header in enumerate(headers)
        if header in normalized_aliases
    }
    if "input_card" not in mapping.values() and "source" not in mapping.values():
        raise InputBatchError(
            "清单缺少 input_card/source 列；可用列：input_card, case_no, enabled, keyword, expected, checks"
        )

    items: list[dict] = []
    by_key: dict[str, dict] = {}
    warnings: list[str] = []
    for line_no, values in enumerate(rows[1:], start=2):
        row = {
            field: values[index] if index < len(values) else ""
            for index, field in mapping.items()
        }
        if not any(_text(value) for value in row.values()):
            continue
        raw_input = _text(row.get("source") or row.get("input_card"))
        if not raw_input:
            item = {
                "source": "",
                "input_card": "",
                "relative_name": "",
                "name": "",
                "case_no": _text(row.get("case_no")),
                "enabled": False,
                "checks": [],
                "status": "error",
                "warnings": [f"第 {line_no} 行缺少 input_card/source"],
                "format": "清单",
                "lines": 0,
                "hash": "",
                "duplicate_of": "",
                "summary": {},
            }
            items.append(item)
            warnings.append(f"第 {line_no} 行缺少 input_card/source")
            continue

        try:
            kind, relative_name, resolved = _manifest_input(
                raw_input, project, manifest_path.parent
            )
        except InputBatchError as exc:
            kind, relative_name, resolved = "error", "", None
            warnings.append(f"第 {line_no} 行：{exc}")
        if not resolved or not resolved.is_file():
            items.append({
                "source": "",
                "input_card": "",
                "relative_name": _text(row.get("relative_name")),
                "name": Path(raw_input).name,
                "case_no": _text(row.get("case_no")),
                "enabled": False,
                "checks": [],
                "status": "error",
                "warnings": [f"第 {line_no} 行输入卡不存在: {raw_input}"],
                "format": "清单",
                "lines": 0,
                "hash": "",
                "duplicate_of": "",
                "summary": {},
            })
            warnings.append(f"第 {line_no} 行输入卡不存在: {raw_input}")
            continue
        if resolved.suffix.lower() not in INPUT_EXTENSIONS:
            items.append({
                "source": "",
                "input_card": "",
                "relative_name": relative_name,
                "name": resolved.name,
                "case_no": _text(row.get("case_no")),
                "enabled": False,
                "checks": [],
                "status": "error",
                "warnings": [f"第 {line_no} 行格式不支持: {resolved.suffix}"],
                "format": "清单",
                "lines": 0,
                "hash": "",
                "duplicate_of": "",
                "summary": {},
            })
            warnings.append(f"第 {line_no} 行格式不支持: {resolved.suffix}")
            continue

        checks, check_warnings = _manifest_checks(row)
        warnings.extend(f"第 {line_no} 行：{text}" for text in check_warnings)
        try:
            target_name = normalize_relative_name(
                _text(row.get("relative_name"))
                or relative_name
                or resolved.name
            )
        except InputBatchError as exc:
            warnings.append(f"第 {line_no} 行：{exc}")
            target_name = resolved.name
        item = {
            "source": str(resolved) if kind == "source" else "",
            "input_card": relative_name if kind == "input_card" else "",
            "relative_name": target_name,
            "name": resolved.name,
            "case_no": _text(row.get("case_no")),
            "enabled": _manifest_enabled(row.get("enabled")),
            "checks": checks,
            "status": "ready",
            "warnings": check_warnings,
            "format": "清单",
            "lines": 0,
            "hash": "",
            "duplicate_of": "",
            "summary": {},
        }
        identity = (
            f"card:{relative_name.casefold()}"
            if kind == "input_card"
            else f"source:{item['source'].casefold()}"
        )
        previous = by_key.get(identity)
        if previous is None:
            by_key[identity] = item
            items.append(item)
            continue
        existing_checks = {
            (check["target"], check["value"]) for check in previous["checks"]
        }
        for check in checks:
            pair = (check["target"], check["value"])
            if pair not in existing_checks:
                existing_checks.add(pair)
                previous["checks"].append(check)
        if item["case_no"] and previous["case_no"] and item["case_no"] != previous["case_no"]:
            previous["warnings"].append(
                f"同一输入卡存在多个用例编号，保留 {previous['case_no']}"
            )
        elif item["case_no"] and not previous["case_no"]:
            previous["case_no"] = item["case_no"]
        previous["enabled"] = bool(previous["enabled"] or item["enabled"])
        previous["warnings"].extend(item["warnings"])

    if not items:
        raise InputBatchError("清单没有数据行")
    if len(items) > MAX_BATCH_FILES:
        raise InputBatchError(
            f"清单最多导入 {MAX_BATCH_FILES} 张输入卡，当前 {len(items)} 张；"
            "请拆分清单后分批导入"
        )

    counts = {
        "total": len(items),
        "ready": sum(1 for item in items if item["status"] == "ready"),
        "error": sum(1 for item in items if item["status"] == "error"),
        "checks": sum(len(item["checks"]) for item in items),
    }
    return {
        "ok": True,
        "path": str(manifest_path),
        "items": items,
        "counts": counts,
        "warnings": warnings,
    }


def _is_hidden(relative: Path) -> bool:
    return any(
        part.startswith(".") or part.startswith("~$")
        for part in relative.parts
    )


def _summary_value(summary: dict, *keys: str, default: Any = "") -> Any:
    for key in keys:
        value = summary.get(key)
        if value not in (None, "", []):
            return value
    return default


def _scan_one(path: Path, relative_name: str) -> dict:
    item = {
        "source": str(path),
        "name": path.name,
        "relative_name": relative_name,
        "size": 0,
        "hash": "",
        "format": "未知",
        "format_key": "",
        "lines": 0,
        "cards": 0,
        "status": "ready",
        "warnings": [],
        "duplicate_of": "",
        "summary": {},
    }
    try:
        stat = path.stat()
        item["size"] = stat.st_size
        if stat.st_size <= 0:
            item["status"] = "error"
            item["warnings"].append("空文件")
            return item
        if stat.st_size > MAX_INPUT_BYTES:
            item["status"] = "error"
            item["warnings"].append(
                f"文件超过 {MAX_INPUT_BYTES // (1024 * 1024)} MB，已跳过"
            )
            return item
        item["hash"] = file_hash(path)
        parsed = parse_input_file(path, display_path=relative_name)
    except (OSError, ValueError) as exc:
        item["status"] = "error"
        item["warnings"].append(f"读取失败: {exc}")
        return item

    if parsed.get("error"):
        item["status"] = "error"
        item["warnings"].append(str(parsed["error"]))
        return item

    summary = parsed.get("summary") or {}
    item["summary"] = {
        key: summary.get(key)
        for key in (
            "profile",
            "profile_label",
            "format",
            "encoding",
            "total_lines",
            "nonempty_lines",
            "total_cards",
            "effective_cards",
            "has_end_card",
            "title",
            "warnings",
        )
        if key in summary
    }
    item["format_key"] = _summary_value(summary, "profile", default="")
    item["format"] = _summary_value(
        summary, "profile_label", "profile", default="未知"
    )
    item["lines"] = int(
        _summary_value(summary, "total_lines", "nonempty_lines", default=0) or 0
    )
    item["cards"] = int(
        _summary_value(summary, "effective_cards", "total_cards", default=0) or 0
    )
    item["warnings"] = list(summary.get("warnings") or [])
    return item


def _collect_paths(
    paths: Any, folder: Any, recursive: bool
) -> list[tuple[Path, str]]:
    entries: list[tuple[Path, str]] = []
    seen: set[Path] = set()

    folder_text = _text(folder)
    if folder_text:
        root = Path(folder_text).expanduser().resolve()
        if not root.is_dir():
            raise InputBatchError(f"文件夹不存在: {root}")
        iterator = root.rglob("*") if recursive else root.iterdir()
        for path in iterator:
            try:
                if not path.is_file() or path.is_symlink():
                    continue
                relative = path.relative_to(root)
            except (OSError, ValueError):
                continue
            if _is_hidden(relative):
                continue
            if path.suffix.lower() not in INPUT_EXTENSIONS:
                continue
            resolved = path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            entries.append((resolved, relative.as_posix()))

    raw_paths = paths if isinstance(paths, (list, tuple)) else []
    for raw in raw_paths:
        text = _text(raw)
        if not text:
            continue
        path = Path(text).expanduser().resolve()
        if not path.is_file():
            raise InputBatchError(f"输入卡不存在: {path}")
        if path.suffix.lower() not in INPUT_EXTENSIONS:
            raise InputBatchError(f"不支持的输入卡格式: {path.name}")
        if path in seen:
            continue
        seen.add(path)
        entries.append((path, path.name))

    entries.sort(key=lambda item: item[1].casefold())
    return entries


def scan_batch_inputs(
    paths: Any = None,
    folder: Any = "",
    *,
    recursive: bool = True,
    software_key: str = "",
    max_files: int = MAX_BATCH_FILES,
) -> dict:
    """扫描文件和文件夹，返回解析预检结果，不写入项目。"""
    entries = _collect_paths(paths, folder, recursive)
    if not entries:
        raise InputBatchError("没有找到可导入的输入卡")
    if len(entries) > max_files:
        raise InputBatchError(
            f"一次最多导入 {max_files} 张输入卡，当前 {len(entries)} 张；"
            "请缩小文件夹范围或分批导入"
        )

    items: list[dict] = []
    seen_hashes: dict[str, str] = {}
    for path, relative_name in entries:
        item = _scan_one(path, relative_name)
        digest = item.get("hash") or ""
        if digest:
            first = seen_hashes.get(digest)
            if first:
                item["duplicate_of"] = first
                item["warnings"].append(f"内容与 {first} 重复")
            else:
                seen_hashes[digest] = item["relative_name"]
        items.append(item)

    counts = {
        "total": len(items),
        "ready": sum(1 for item in items if item["status"] == "ready"),
        "error": sum(1 for item in items if item["status"] == "error"),
        "duplicate": sum(1 for item in items if item["duplicate_of"]),
    }
    return {
        "ok": True,
        "items": items,
        "counts": counts,
        "software_key": _text(software_key),
        "folder": str(folder or ""),
        "recursive": bool(recursive),
    }


def resolve_target_dir(project: Any, value: Any = "") -> tuple[Path, str]:
    """把归档目录解析为项目 inputs 下的绝对路径和相对路径。"""
    inputs_root = (Path(project.root) / "inputs").resolve()
    text = _text(value) or f"batch-{datetime.now():%Y%m%d}"
    text = text.replace("\\", "/").strip("/")
    if text.lower().startswith("inputs/"):
        text = text[7:]
    relative = normalize_relative_name(text)
    target = (inputs_root / relative).resolve()
    try:
        target.relative_to(inputs_root)
    except ValueError as exc:
        raise InputBatchError("归档目录必须位于项目 inputs 目录内") from exc
    return target, relative


def _unique_destination(destination: Path, used: set[Path]) -> Path:
    stem = destination.stem
    suffix = destination.suffix
    parent = destination.parent
    index = 2
    while True:
        candidate = parent / f"{stem}-{index}{suffix}"
        if not candidate.exists() and candidate.resolve() not in used:
            return candidate
        index += 1


def copy_batch_inputs(project: Any, items: list[dict], target_dir: str) -> dict:
    """把扫描结果复制到项目 inputs/，返回带 input_card 的条目。"""
    target_root, target_rel = resolve_target_dir(project, target_dir)
    project_root = Path(project.root).resolve()
    inputs_root = (project_root / "inputs").resolve()
    target_root.mkdir(parents=True, exist_ok=True)

    copied: list[dict] = []
    created: list[Path] = []
    used: set[Path] = set()
    for item in items or []:
        entry = dict(item)
        if entry.get("enabled") is False:
            entry["action"] = "skipped"
            copied.append(entry)
            continue

        source_text = _text(entry.get("source"))
        if not source_text:
            input_card = _text(entry.get("input_card"))
            if not input_card:
                raise InputBatchError("输入卡缺少 source 或 input_card")
            entry["action"] = "reuse"
            entry["input_card"] = normalize_relative_name(input_card)
            copied.append(entry)
            continue

        source = Path(source_text).expanduser().resolve()
        if not source.is_file():
            raise InputBatchError(f"输入卡不存在: {source}")
        if source.suffix.lower() not in INPUT_EXTENSIONS:
            raise InputBatchError(f"不支持的输入卡格式: {source.name}")
        size = source.stat().st_size
        if size <= 0:
            raise InputBatchError(f"输入卡为空文件: {source.name}")
        if size > MAX_INPUT_BYTES:
            raise InputBatchError(
                f"输入卡超过 {MAX_INPUT_BYTES // (1024 * 1024)} MB: {source.name}"
            )

        digest = file_hash(source)
        expected = _text(entry.get("hash"))
        if expected and expected != digest:
            raise InputBatchError(
                f"输入卡在扫描后发生变化，请重新扫描: {source.name}"
            )

        relative_name = normalize_relative_name(
            entry.get("relative_name") or source.name
        )
        destination = (target_root / relative_name).resolve()
        try:
            destination.relative_to(target_root)
        except ValueError as exc:
            raise InputBatchError("目标路径越界") from exc
        destination.parent.mkdir(parents=True, exist_ok=True)

        if destination.exists() and not destination.is_file():
            destination = _unique_destination(destination, used)
            action = "renamed"
        elif destination.exists() and destination.is_file():
            if file_hash(destination) == digest:
                action = "reuse"
            else:
                destination = _unique_destination(destination, used)
                action = "renamed"
        else:
            action = "copied"

        if action in {"copied", "renamed"}:
            temp = destination.with_name(
                f"{destination.name}.part-{uuid.uuid4().hex[:8]}"
            )
            try:
                shutil.copy2(source, temp)
                temp.replace(destination)
            except OSError as exc:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise InputBatchError(f"复制输入卡失败: {source.name}: {exc}") from exc
            created.append(destination)

        used.add(destination.resolve())
        entry.update({
            "action": action,
            "hash": digest,
            "input_card": destination.relative_to(inputs_root).as_posix(),
            "target": str(destination),
            "target_rel": destination.relative_to(project_root).as_posix(),
        })
        copied.append(entry)

    counts = {
        "total": len(copied),
        "copied": sum(1 for item in copied if item.get("action") == "copied"),
        "renamed": sum(1 for item in copied if item.get("action") == "renamed"),
        "reused": sum(1 for item in copied if item.get("action") == "reuse"),
        "skipped": sum(1 for item in copied if item.get("action") == "skipped"),
    }
    return {
        "items": copied,
        "target_dir": target_rel,
        "created": created,
        "counts": counts,
    }


def new_batch_id() -> str:
    return f"batch-{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"


def write_batch_report(project: Any, batch_id: str, payload: dict) -> dict:
    """写入批次 manifest 和 CSV 报告，返回项目相对路径。"""
    root = Path(project.root).resolve()
    report_dir = root / ".prisma" / "imports" / batch_id
    report_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "batch_id": batch_id,
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        **payload,
    }
    manifest_path = report_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    csv_path = report_dir / "report.csv"
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            ["输入卡", "源文件", "SHA-256", "用例编号", "动作", "状态", "警告"]
        )
        for item in payload.get("items") or []:
            writer.writerow([
                item.get("input_card") or item.get("relative_name") or "",
                item.get("source") or "",
                item.get("hash") or "",
                item.get("case_no") or "",
                item.get("action") or "",
                item.get("status") or "",
                "；".join(str(value) for value in item.get("warnings") or []),
            ])
    return {
        "batch_id": batch_id,
        "directory": report_dir.relative_to(root).as_posix(),
        "manifest": manifest_path.relative_to(root).as_posix(),
        "csv": csv_path.relative_to(root).as_posix(),
    }


def _imports_root(project: Any) -> Path:
    return (Path(project.root).resolve() / ".prisma" / "imports").resolve()


def _batch_dir(project: Any, batch_id: Any) -> Path:
    text = _text(batch_id)
    if not text or not _BATCH_ID.fullmatch(text) or ".." in text:
        raise InputBatchError("批次号无效")
    root = _imports_root(project)
    target = (root / text).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise InputBatchError("批次目录越界") from exc
    return target


def _project_member(root: Path, value: Any) -> Path | None:
    text = _text(value).replace("\\", "/")
    if not text:
        return None
    raw = Path(text)
    if raw.is_absolute() or ":" in text or ".." in raw.parts:
        raise InputBatchError("批次文件路径越界")
    target = (root / raw).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise InputBatchError("批次文件路径越界") from exc
    return target


def _batch_input_targets(
    project: Any, manifest: dict
) -> list[tuple[Path, str]]:
    root = Path(project.root).resolve()
    inputs_root = (root / "inputs").resolve()

    def normalize_rel(value: Any) -> str:
        return _text(value).replace("\\", "/")

    hashes = {}
    for item in manifest.get("items") or []:
        if not isinstance(item, dict):
            continue
        rel = normalize_rel(item.get("target_rel"))
        if not rel:
            input_card = normalize_rel(item.get("input_card"))
            if input_card:
                rel = "inputs/" + input_card
        if rel and item.get("hash"):
            hashes[rel] = str(item["hash"])

    raw_created = manifest.get("created")
    if isinstance(raw_created, list) and raw_created:
        candidates = [
            (normalize_rel(value), hashes.get(normalize_rel(value), ""))
            for value in raw_created
        ]
    else:
        candidates = []
        for item in manifest.get("items") or []:
            if not isinstance(item, dict):
                continue
            if item.get("action") not in {"copied", "renamed"}:
                continue
            rel = normalize_rel(item.get("target_rel"))
            if not rel:
                input_card = normalize_rel(item.get("input_card"))
                if input_card:
                    rel = "inputs/" + input_card
            if rel:
                candidates.append((rel, str(item.get("hash") or "")))

    targets: list[tuple[Path, str]] = []
    seen: set[Path] = set()
    for rel, digest in candidates:
        target = _project_member(root, rel)
        if target is None:
            continue
        try:
            target.relative_to(inputs_root)
        except ValueError as exc:
            raise InputBatchError(f"批次输入卡不在 inputs 目录内: {rel}") from exc
        if target in seen:
            continue
        seen.add(target)
        targets.append((target, digest))
    return targets


def list_batch_reports(project: Any, limit: int = 20) -> dict:
    """列出项目内最近的批量导入/建剧批次。"""
    root = _imports_root(project)
    if not root.is_dir():
        return {"batches": [], "total": 0}
    batches = []
    for directory in root.iterdir():
        if not directory.is_dir():
            continue
        manifest_path = directory / "manifest.json"
        if not manifest_path.is_file():
            continue
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        items = manifest.get("items") or []
        scripts = manifest.get("scripts")
        if not isinstance(scripts, list):
            scripts = []
        script_paths = [
            _text(entry.get("path"))
            for entry in scripts
            if isinstance(entry, dict) and _text(entry.get("path"))
        ]
        if not script_paths and manifest.get("script"):
            script_paths = [_text(manifest.get("script"))]
        batches.append({
            "batch_id": manifest.get("batch_id") or directory.name,
            "created_at": manifest.get("created_at") or "",
            "kind": manifest.get("kind") or "",
            "script": script_paths[0] if len(script_paths) == 1 else "",
            "scripts": script_paths,
            "script_count": len(script_paths),
            "target_dir": manifest.get("target_dir") or "",
            "item_count": len(items),
            "created_count": len(manifest.get("created") or []),
            "backup": manifest.get("backup") or "",
            "rolled_back": (directory / "rollback.json").is_file(),
            "mtime": directory.stat().st_mtime,
        })
    batches.sort(
        key=lambda item: (item["created_at"], item["mtime"]), reverse=True
    )
    total = len(batches)
    return {"batches": batches[: max(1, int(limit))], "total": total}


def _prune_empty_dirs(start: Path, stop: Path) -> None:
    current = start
    while current != stop:
        try:
            current.relative_to(stop)
        except ValueError:
            return
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent


def rollback_batch(project: Any, batch_id: Any) -> dict:
    """按批次 manifest 回滚输入卡，并在有备份时恢复剧本。"""
    report_dir = _batch_dir(project, batch_id)
    manifest_path = report_dir / "manifest.json"
    if not manifest_path.is_file():
        raise InputBatchError("批次不存在或缺少 manifest.json")
    marker = report_dir / "rollback.json"
    if marker.is_file():
        raise InputBatchError("该批次已经回滚，不能重复执行")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise InputBatchError(f"读取批次清单失败: {exc}") from exc

    root = Path(project.root).resolve()
    inputs_root = (root / "inputs").resolve()
    targets = _batch_input_targets(project, manifest)

    script_targets: list[tuple[Path, Path | None, Any]] = []
    if manifest.get("kind") == "script":
        raw_scripts = manifest.get("scripts")
        entries = (
            raw_scripts
            if isinstance(raw_scripts, list) and raw_scripts
            else [{
                "path": manifest.get("script"),
                "backup": manifest.get("backup"),
                "existed": manifest.get("script_existed"),
            }]
        )
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            script = _project_member(root, entry.get("path"))
            if script is None or script.suffix.lower() != ".xlsx":
                raise InputBatchError("批次剧本路径无效")
            backup = None
            backup_rel = _text(entry.get("backup"))
            if backup_rel:
                backup = _project_member(root, backup_rel)
                if backup is None or not backup.is_file():
                    raise InputBatchError("批次剧本备份不存在，无法安全回滚")
            elif entry.get("existed") is not False and script.is_file():
                raise InputBatchError("该批次没有记录剧本备份，无法安全回滚")
            script_targets.append((script, backup, entry.get("existed")))
        if not script_targets:
            raise InputBatchError("批次剧本路径无效")

    restored_scripts: list[str] = []
    removed_scripts: list[str] = []
    for script, backup, existed in script_targets:
        rel = script.relative_to(root).as_posix()
        if backup is not None:
            try:
                shutil.copy2(backup, script)
            except OSError as exc:
                raise InputBatchError(f"恢复剧本失败: {exc}") from exc
            restored_scripts.append(rel)
        elif existed is False and script.is_file():
            try:
                script.unlink()
            except OSError as exc:
                raise InputBatchError(f"删除批次剧本失败: {exc}") from exc
            removed_scripts.append(rel)

    deleted = []
    skipped = []
    for target, expected_hash in targets:
        if not target.is_file():
            continue
        if expected_hash and file_hash(target) != expected_hash:
            skipped.append(target.relative_to(root).as_posix())
            continue
        try:
            target.unlink()
        except OSError as exc:
            raise InputBatchError(f"删除输入卡失败: {target.name}: {exc}") from exc
        deleted.append(target.relative_to(root).as_posix())
        _prune_empty_dirs(target.parent, inputs_root)

    scripts = [
        script.relative_to(root).as_posix()
        for script, _, _ in script_targets
    ]
    single = len(scripts) == 1
    result = {
        "batch_id": _text(batch_id),
        "directory": report_dir.relative_to(root).as_posix(),
        "script": scripts[0] if single else "",
        "scripts": scripts,
        "deleted_inputs": deleted,
        "skipped_inputs": skipped,
        "restored_script": restored_scripts[0] if single and restored_scripts else "",
        "removed_script": bool(removed_scripts),
        "restored_scripts": restored_scripts,
        "removed_scripts": removed_scripts,
        "rolled_back_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    marker.write_text(
        json.dumps(result, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return result
