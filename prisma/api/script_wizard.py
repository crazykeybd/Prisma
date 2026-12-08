"""测试剧本向导：把「用例 × 参数矩阵」展开成标准剧本行。

剧本每行固定 7 个数据单元格（不含首列编号）：

    0 运行目录 | 1 关键词 | 2 object | 3..6 参数 1..4

一个用例的标准结构是：

    folder_prep(建目录、拷输入卡) → modify_inp × N(可选)
    → run_software(运行被测软件) → check_output × M(可选)

本模块只做纯数据转换，便于单独测试；写文件仍由 API 层的 save_script 完成。
"""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from typing import Any

from common.input_batch import (
    INPUT_EXTENSIONS,
    MAX_INPUT_BYTES,
    InputBatchError,
    normalize_relative_name,
)
from software import get_adapter, software_catalog
from software.base import SoftwareAdapterError

MAX_CASES = 60
MAX_BATCH_CASES = 200
DEFAULT_RUN_DIR_TEMPLATE = "test_cases/{case}"
DEFAULT_TIMEOUT = 600
RUN_KEYWORD = "run_software"

_BAD_NAME_CHARS = re.compile(r'[\\/:*?"<>|]')
_PLACEHOLDER = re.compile(r"\{case\}|\{no\}|\{index\}", re.IGNORECASE)
_SAFE_CASE_STEM = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{index}" for index in range(1, 10)),
    *(f"LPT{index}" for index in range(1, 10)),
}


class ScriptWizardError(ValueError):
    """剧本向导入参不合法。"""


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _as_int(value: Any, label: str, default: int, low: int, high: int) -> int:
    raw = _text(value)
    if not raw:
        return default
    try:
        number = int(float(raw))
    except (TypeError, ValueError) as exc:
        raise ScriptWizardError(f"{label}必须是整数: {raw}") from exc
    if number < low or number > high:
        raise ScriptWizardError(f"{label}必须在 {low} ~ {high} 之间: {number}")
    return number


def case_numbers(
    prefix: str = "TC", count: int = 1, start: int = 1
) -> list[str]:
    """生成用例编号，例如 TC-01、TC-02。"""
    prefix = _text(prefix) or "TC"
    if _BAD_NAME_CHARS.search(prefix):
        raise ScriptWizardError('用例前缀不能包含 \\ / : * ? " < > | 等字符')
    count = _as_int(count, "用例数量", 1, 1, MAX_CASES)
    start = _as_int(start, "起始编号", 1, 1, 9999)
    width = max(2, len(str(start + count - 1)))
    return [f"{prefix}-{index:0{width}d}" for index in range(start, start + count)]


def run_dir_for(template: str, case_no: str) -> str:
    """按模板生成运行目录。"""
    text = _text(template) or DEFAULT_RUN_DIR_TEMPLATE
    directory = text.replace("\\", "/")
    directory = (
        directory.replace("{case}", case_no)
        .replace("{CASE}", case_no)
        .replace("{no}", case_no)
        .replace("{index}", case_no)
    )
    if Path(directory).is_absolute() or directory.startswith("/"):
        raise ScriptWizardError("运行目录必须是项目内的相对路径")
    if ".." in Path(directory).parts:
        raise ScriptWizardError("运行目录不能使用 ..，必须位于项目内")
    return directory.rstrip("/")


def _matrix_rows(items, count: int, label: str) -> list[dict]:
    """把参数矩阵行整理成 {target, values, card}。"""
    rows = []
    for index, item in enumerate(items or [], start=1):
        if not isinstance(item, dict):
            continue
        target = _text(item.get("target") or item.get("keyword"))
        values = [_text(value) for value in (item.get("values") or [])]
        values = values[:count] + [""] * max(0, count - len(values))
        if not target:
            if any(values):
                raise ScriptWizardError(f"第 {index} 个{label}缺少变量定位或结果关键字")
            continue
        if not any(values):
            continue
        rows.append({
            "target": target,
            "card": _text(item.get("card")),
            "values": values,
        })
    return rows


def normalize_spec(spec: Any, project=None, library=None) -> dict:
    """补全默认值并校验，返回可直接生成剧本的规格。"""
    spec = spec if isinstance(spec, dict) else {}
    software_key = _text(spec.get("software_key")) or _text(
        getattr(project, "software_key", "")
    )
    if not software_key:
        software_key = "relap5"
    try:
        adapter = get_adapter(software_key, library)
    except SoftwareAdapterError as exc:
        raise ScriptWizardError(str(exc)) from exc

    executable = _text(spec.get("executable")) or _text(
        getattr(adapter, "executable_name", "")
    )
    if not executable:
        raise ScriptWizardError("可执行程序不能为空")

    declared_inputs = [
        _text(name)
        for name in (getattr(adapter, "input_filenames", ()) or ())
        if _text(name)
    ]
    input_card = _text(spec.get("input_card")) or _text(
        getattr(adapter, "input_filename", "")
    )
    if not input_card:
        input_card = declared_inputs[0] if declared_inputs else "input.txt"

    output = _text(spec.get("output")) or _text(
        getattr(adapter, "output_filename", "")
    )
    if not output:
        output = "output.txt"

    prefix = _text(spec.get("prefix")) or "TC"
    count = _as_int(spec.get("count"), "用例数量", 1, 1, MAX_CASES)
    start = _as_int(spec.get("start"), "起始编号", 1, 1, 9999)
    numbers = case_numbers(prefix, count, start)

    template = _text(spec.get("run_dir_template")) or DEFAULT_RUN_DIR_TEMPLATE
    if len(numbers) > 1 and not _PLACEHOLDER.search(template):
        raise ScriptWizardError(
            "运行目录模板必须包含 {case}，否则所有用例会写入同一目录"
        )

    timeout = _as_int(
        spec.get("timeout"),
        "超时（秒）",
        int(getattr(adapter, "timeout_sec", 0) or DEFAULT_TIMEOUT),
        1,
        86400,
    )

    return {
        "software_key": adapter.key,
        "executable": executable,
        "input_card": input_card,
        "output": output,
        "timeout": timeout,
        "prefix": prefix,
        "count": count,
        "start": start,
        "case_numbers": numbers,
        "run_dir_template": template,
        "variables": _matrix_rows(spec.get("variables"), count, "变量"),
        "checks": _matrix_rows(spec.get("checks"), count, "检查项"),
    }


def build_cases(spec: Any, project=None, library=None) -> list[dict]:
    """按规格生成剧本用例（每个用例一组 7 列数据行）。"""
    data = normalize_spec(spec, project, library)
    input_card = data["input_card"]
    output = data["output"]
    software_key = data["software_key"]
    cases = []
    for index, case_no in enumerate(data["case_numbers"]):
        run_dir = run_dir_for(data["run_dir_template"], case_no)
        rows = [[
            run_dir,
            "folder_prep",
            case_no,
            input_card,
            data["executable"],
            "",
            "",
        ]]
        for variable in data["variables"]:
            value = variable["values"][index]
            if not value:
                continue
            rows.append([
                run_dir,
                "modify_inp",
                variable["card"] or input_card,
                variable["target"],
                value,
                "",
                "",
            ])
        rows.append([
            run_dir,
            RUN_KEYWORD,
            data["executable"],
            software_key,
            input_card,
            output,
            str(data["timeout"]),
        ])
        for check in data["checks"]:
            value = check["values"][index]
            if not value:
                continue
            rows.append([
                run_dir,
                "check_output",
                output,
                check["target"],
                value,
                software_key,
                "",
            ])
        cases.append({"no": case_no, "rows": rows})
    return cases


def _project_inputs(project, adapter) -> list[str]:
    """列出项目 inputs 目录中可用的输入卡（含软件专属子目录）。"""
    names: list[str] = []
    root = getattr(project, "root", None)
    if root:
        base = Path(root) / "inputs"
        candidates = [base, base / adapter.key]
        for directory in candidates:
            if not directory.is_dir():
                continue
            try:
                entries = sorted(directory.iterdir(), key=lambda p: p.name.lower())
            except OSError:
                continue
            for entry in entries:
                if not entry.is_file() or entry.name.startswith("."):
                    continue
                if entry.parent == base:
                    names.append(entry.name)
                else:
                    names.append(f"{entry.parent.name}/{entry.name}")
    return names


def _preferred_project_input(inputs: list[str], adapter) -> str:
    """优先选择适配器声明且真实存在的输入卡，否则使用项目中的第一张卡。"""
    if not inputs:
        declared = _text(getattr(adapter, "input_filename", ""))
        if declared:
            return declared
        for name in (getattr(adapter, "input_filenames", ()) or ()):
            if _text(name):
                return _text(name)
        return "input.txt"

    declared_names = [
        _text(name)
        for name in (
            getattr(adapter, "input_filename", ""),
            *(getattr(adapter, "input_filenames", ()) or ()),
        )
        if _text(name)
    ]
    for declared in declared_names:
        declared_folded = declared.casefold()
        exact = next(
            (name for name in inputs if name.casefold() == declared_folded),
            "",
        )
        if exact:
            return exact
        basename = next(
            (
                name for name in inputs
                if Path(name).name.casefold() == Path(declared).name.casefold()
            ),
            "",
        )
        if basename:
            return basename
    return inputs[0]


def wizard_defaults(project=None, library=None) -> dict:
    """返回向导表单的默认值（来自当前项目与软件库）。"""
    software_key = _text(getattr(project, "software_key", "")) or "relap5"
    try:
        adapter = get_adapter(software_key, library)
    except SoftwareAdapterError as exc:
        raise ScriptWizardError(str(exc)) from exc

    options = []
    for item in software_catalog(library):
        declared = [
            str(name) for name in (item.get("input_filenames") or [])
            if str(name or "").strip()
        ]
        options.append({
            "key": item.get("key", ""),
            "display_name": item.get("display_name", item.get("key", "")),
            "available": bool(item.get("available")),
            "executable": item.get("executable_name", ""),
            "input_card": item.get("input_filename", "")
            or (declared[0] if declared else ""),
            "output": item.get("output_filename", ""),
            "timeout": int(item.get("timeout_sec") or 0),
        })

    inputs = _project_inputs(project, adapter)
    input_card = _preferred_project_input(inputs, adapter)

    return {
        "software_key": adapter.key,
        "software_name": getattr(adapter, "display_name", adapter.key),
        "software_options": options,
        "executable": _text(getattr(adapter, "executable_name", "")),
        "input_card": input_card,
        "inputs": inputs,
        "output": _text(getattr(adapter, "output_filename", "")) or "output.txt",
        "timeout": int(getattr(adapter, "timeout_sec", 0) or DEFAULT_TIMEOUT),
        "prefix": "TC",
        "count": 3,
        "start": 1,
        "run_dir_template": DEFAULT_RUN_DIR_TEMPLATE,
        "script_path": "data/test_data.xlsx",
        "case_numbers": case_numbers("TC", 3, 1),
    }


def _batch_case_numbers(prefix: str, count: int, start: int) -> list[str]:
    width = max(2, len(str(start + count - 1)))
    return [f"{prefix}-{index:0{width}d}" for index in range(start, start + count)]


def _sanitize_case_no(value: Any) -> str:
    text = _text(value)
    if not text:
        return ""
    text = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "-", text)
    text = re.sub(r"\s+", "_", text)
    text = re.sub(r"[-_]{2,}", lambda match: match.group(0)[0], text)
    text = text.strip(" ._-")
    if not text:
        return ""
    if text.split(".")[0].upper() in _WINDOWS_RESERVED:
        text = "CASE-" + text
    return text[:40].rstrip(" ._-")


def _unique_case_no(value: str, used: set[str]) -> str:
    base = value or "TC-001"
    candidate = base
    index = 2
    while candidate.casefold() in used:
        candidate = f"{base}-{index}"
        index += 1
    used.add(candidate.casefold())
    return candidate


def _normalize_target_dir(value: Any) -> str:
    text = _text(value) or f"batch-{date.today():%Y%m%d}"
    text = text.replace("\\", "/").strip("/")
    if text.lower().startswith("inputs/"):
        text = text[7:]
    if (
        not text
        or Path(text).is_absolute()
        or ":" in text
        or ".." in Path(text).parts
    ):
        raise ScriptWizardError("归档目录必须是项目 inputs 下的相对路径")
    parts = [part for part in Path(text).parts if part not in ("", ".")]
    if not parts:
        raise ScriptWizardError("归档目录不能为空")
    return "/".join(parts)


def _normalize_batch_checks(value: Any, label: str) -> list[dict]:
    checks: list[dict] = []
    for index, raw in enumerate(value or [], start=1):
        if not isinstance(raw, dict):
            continue
        target = _text(raw.get("target") or raw.get("keyword"))
        expected = _text(raw.get("value") or raw.get("expected"))
        if not target and not expected:
            continue
        if not target:
            raise ScriptWizardError(
                f"{label}第 {index} 个检查项缺少结果关键字"
            )
        if not expected:
            raise ScriptWizardError(
                f"{label}的检查项 {target} 缺少期望值"
            )
        checks.append({"target": target, "value": expected})
    return checks


def _is_enabled(value: Any) -> bool:
    if value is None:
        return True
    return _text(value).casefold() not in {"0", "false", "no", "off"}


def normalize_batch_spec(spec: Any, project=None, library=None) -> dict:
    """校验批量建剧规格，返回一张卡一个用例的规范化数据。"""
    spec = spec if isinstance(spec, dict) else {}
    software_key = _text(spec.get("software_key")) or _text(
        getattr(project, "software_key", "")
    )
    if not software_key:
        software_key = "relap5"
    try:
        adapter = get_adapter(software_key, library)
    except SoftwareAdapterError as exc:
        raise ScriptWizardError(str(exc)) from exc

    executable = _text(spec.get("executable")) or _text(
        getattr(adapter, "executable_name", "")
    )
    if not executable:
        raise ScriptWizardError("可执行程序不能为空")

    output = _text(spec.get("output")) or _text(
        getattr(adapter, "output_filename", "")
    )
    if not output:
        output = "output.txt"

    timeout = _as_int(
        spec.get("timeout"),
        "超时（秒）",
        int(getattr(adapter, "timeout_sec", 0) or DEFAULT_TIMEOUT),
        1,
        86400,
    )
    prefix = _text(spec.get("prefix")) or "TC"
    case_numbers(prefix, 1, 1)
    start = _as_int(spec.get("start"), "起始编号", 1, 1, 9999)
    template = _text(spec.get("run_dir_template")) or DEFAULT_RUN_DIR_TEMPLATE
    run_dir_for(template, "TC-01")
    target_dir = _normalize_target_dir(spec.get("target_dir"))

    raw_items = spec.get("inputs")
    if not isinstance(raw_items, list) or not raw_items:
        raise ScriptWizardError("请至少选择一张输入卡")
    if len(raw_items) > MAX_BATCH_CASES:
        raise ScriptWizardError(
            f"一次最多生成 {MAX_BATCH_CASES} 个用例，当前 {len(raw_items)} 张；"
            "请分批导入"
        )
    if len(raw_items) > 1 and not _PLACEHOLDER.search(template):
        raise ScriptWizardError(
            "运行目录模板必须包含 {case}，否则所有用例会写入同一目录"
        )

    fallback_numbers = _batch_case_numbers(prefix, len(raw_items), start)
    used_numbers: set[str] = set()
    items: list[dict] = []
    for index, raw in enumerate(raw_items, start=1):
        if not isinstance(raw, dict):
            raise ScriptWizardError(f"第 {index} 张输入卡格式无效")

        source_text = _text(raw.get("source"))
        input_card_text = _text(raw.get("input_card"))
        relative_name = _text(raw.get("relative_name"))
        source_value = ""
        if source_text:
            source = Path(source_text).expanduser()
            if not source.is_file():
                raise ScriptWizardError(f"输入卡不存在: {source}")
            if source.suffix.lower() not in INPUT_EXTENSIONS:
                raise ScriptWizardError(f"不支持的输入卡格式: {source.name}")
            size = source.stat().st_size
            if size <= 0:
                raise ScriptWizardError(f"输入卡为空文件: {source.name}")
            if size > MAX_INPUT_BYTES:
                raise ScriptWizardError(
                    f"输入卡超过 {MAX_INPUT_BYTES // (1024 * 1024)} MB: {source.name}"
                )
            source = source.resolve()
            source_value = str(source)
            try:
                relative_name = normalize_relative_name(
                    relative_name or source.name
                )
            except InputBatchError as exc:
                raise ScriptWizardError(str(exc)) from exc
            input_card = f"{target_dir}/{relative_name}"
        elif input_card_text:
            try:
                input_card = normalize_relative_name(input_card_text)
            except InputBatchError as exc:
                raise ScriptWizardError(str(exc)) from exc
        else:
            raise ScriptWizardError(f"第 {index} 张输入卡缺少文件路径")

        requested = _text(raw.get("case_no"))
        if requested:
            base = _sanitize_case_no(requested)
            if not base:
                raise ScriptWizardError(f"第 {index} 张输入卡的用例编号无效")
        else:
            stem = Path(relative_name or source_value or input_card).stem
            if _SAFE_CASE_STEM.fullmatch(stem):
                base = f"{prefix}-{stem.upper()}"
            else:
                base = fallback_numbers[index - 1]
        case_no = _unique_case_no(base, used_numbers)

        items.append({
            "source": source_value,
            "relative_name": relative_name,
            "input_card": input_card,
            "case_no": case_no,
            "enabled": _is_enabled(raw.get("enabled")),
            "checks": _normalize_batch_checks(
                raw.get("checks"), f"第 {index} 张输入卡"
            ),
            "hash": _text(raw.get("hash")),
            "status": _text(raw.get("status")),
            "format": _text(raw.get("format")),
            "lines": _as_int(raw.get("lines"), "行数", 0, 0, 10**9),
            "duplicate_of": _text(raw.get("duplicate_of")),
            "warnings": [str(value) for value in (raw.get("warnings") or [])],
        })

    if not any(item["enabled"] for item in items):
        raise ScriptWizardError("请至少启用一张输入卡")

    return {
        "software_key": adapter.key,
        "executable": executable,
        "output": output,
        "timeout": timeout,
        "prefix": prefix,
        "start": start,
        "run_dir_template": template,
        "target_dir": target_dir,
        "items": items,
        "case_numbers": [
            item["case_no"] for item in items if item["enabled"]
        ],
    }


def build_batch_cases_from_data(data: dict) -> list[dict]:
    """把规范化批量数据展开成剧本用例行。"""
    cases: list[dict] = []
    for item in data.get("items") or []:
        if not item.get("enabled", True):
            continue
        case_no = item["case_no"]
        input_card = item["input_card"]
        run_dir = run_dir_for(data["run_dir_template"], case_no)
        input_name = Path(input_card).name
        rows = [[
            run_dir,
            "folder_prep",
            case_no,
            input_card,
            data["executable"],
            "",
            "",
        ]]
        rows.append([
            run_dir,
            RUN_KEYWORD,
            data["executable"],
            data["software_key"],
            input_name,
            data["output"],
            str(data["timeout"]),
        ])
        for check in item.get("checks") or []:
            rows.append([
                run_dir,
                "check_output",
                data["output"],
                check["target"],
                check["value"],
                data["software_key"],
                "",
            ])
        cases.append({"no": case_no, "rows": rows})
    return cases


def dedupe_batch_case_numbers(
    cases: list[dict], used_numbers, run_dir_template: str
) -> list[dict]:
    """为追加批次避让已有用例编号，并同步运行目录与 folder_prep 标识。"""
    used = {
        str(value).strip().casefold()
        for value in (used_numbers or [])
        if str(value).strip()
    }
    renamed: list[dict] = []
    for case in cases or []:
        old_no = str(case.get("no") or "").strip()
        base = old_no or "TC-001"
        candidate = base
        index = 2
        while candidate.casefold() in used:
            candidate = f"{base}-{index}"
            index += 1
        used.add(candidate.casefold())
        if candidate == old_no:
            continue
        case["no"] = candidate
        new_dir = run_dir_for(run_dir_template, candidate)
        for row in case.get("rows") or []:
            if not row:
                continue
            row[0] = new_dir
            if len(row) > 2 and row[1] == "folder_prep" and str(row[2] or "").strip() == old_no:
                row[2] = candidate
        renamed.append({"from": old_no, "to": candidate})
    return renamed


def batch_size_value(value: Any) -> int:
    """解析「每批用例数」；0 表示不拆分。"""
    return _as_int(value, "每批用例数", 0, 0, MAX_BATCH_CASES)


def split_batch_cases(cases: list[dict], batch_size: int) -> list[list[dict]]:
    """按每批用例数切分用例；size<=0 或不足一批时保持单批。"""
    items = list(cases or [])
    try:
        size = int(batch_size or 0)
    except (TypeError, ValueError):
        size = 0
    if not items:
        return []
    if size <= 0 or len(items) <= size:
        return [items]
    return [items[index:index + size] for index in range(0, len(items), size)]


def batch_script_paths(
    path: Any, case_count: int, batch_size: int
) -> list[str]:
    """根据用例数和每批大小生成剧本文件路径。"""
    text = _text(path)
    if not text:
        raise ScriptWizardError("剧本文件不能为空")
    count = max(0, int(case_count or 0))
    try:
        size = int(batch_size or 0)
    except (TypeError, ValueError):
        size = 0
    chunks = 1
    if size > 0 and count > size:
        chunks = (count + size - 1) // size
    width = max(2, len(str(chunks)))
    if "{batch}" in text:
        return [
            text.replace("{batch}", f"{index:0{width}d}")
            for index in range(1, chunks + 1)
        ]
    if chunks == 1:
        return [text]
    script = Path(text)
    return [
        (
            script.parent
            / f"{script.stem}-{index:0{width}d}{script.suffix}"
        ).as_posix()
        for index in range(1, chunks + 1)
    ]


def build_batch_cases(spec: Any, project=None, library=None) -> list[dict]:
    """批量建剧入口：一张输入卡生成一个用例。"""
    return build_batch_cases_from_data(
        normalize_batch_spec(spec, project, library)
    )
