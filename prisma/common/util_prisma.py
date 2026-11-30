
from pathlib import Path
import logging
import logging.handlers
import sys
import threading
import yaml
from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config" / "config.yaml"
CHECK_LOCK = threading.Lock()


def read_config(path=None):
    p = Path(path) if path else CONFIG_PATH
    if not p.is_absolute():
        p = ROOT / p
    with p.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def resolve_path(value, base=None):
    if value is None:
        return None
    # Configuration files are also shared between Windows and Linux. Accept
    # both separator styles so an existing data\case.xlsx entry keeps working
    # after the workspace is moved to Linux.
    p = Path(str(value).replace("\\", "/"))
    if not p.is_absolute():
        p = (base or ROOT) / p
    return p.resolve()


def read_table(file_path):
    path = resolve_path(file_path)
    wb = load_workbook(path, data_only=True, read_only=False)
    sheet_name = next((name for name in wb.sheetnames if name.lower() == "testcase"), None)
    if sheet_name is None:
        wb.close()
        return []
    ws = wb[sheet_name]
    rows = [[cell.value for cell in row] for row in ws.iter_rows()]
    for merged in ws.merged_cells.ranges:
        top_left = ws.cell(merged.min_row, merged.min_col).value
        for r in range(merged.min_row, merged.max_row + 1):
            for c in range(merged.min_col, merged.max_col + 1):
                if r - 1 < len(rows) and c - 1 < len(rows[r - 1]):
                    rows[r - 1][c - 1] = top_left
    wb.close()
    if not rows:
        return []
    commands = []
    for row in rows[1:]:
        if row and any(v is not None and str(v).strip() != "" for v in row):
            cells = ["" if v is None else str(v).strip() for v in row]
            while cells and cells[-1] == "":
                cells.pop()
            commands.append(cells)
    return commands


def init_log(log_dir=None):
    logger = logging.getLogger("prisma")
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    if not any(getattr(handler, "_prisma_console", False) for handler in logger.handlers):
        console = logging.StreamHandler(sys.stdout)
        console.setFormatter(fmt)
        console._prisma_console = True
        logger.addHandler(console)

    target_dir = Path(log_dir).resolve() if log_dir else (ROOT / "log").resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    current = next(
        (handler for handler in logger.handlers
         if getattr(handler, "_prisma_project_file", False)),
        None,
    )
    target_file = target_dir / "prisma_run.log"
    if current is None or Path(current.baseFilename).resolve() != target_file:
        if current is not None:
            logger.removeHandler(current)
            current.close()
        file_handler = logging.FileHandler(target_file, encoding="utf-8")
        file_handler.setFormatter(fmt)
        file_handler._prisma_project_file = True
        logger.addHandler(file_handler)
    return logger


def release_log_file():
    """Close the project log handler so Windows can move or delete it."""
    logger = logging.getLogger("prisma")
    for handler in list(logger.handlers):
        if not getattr(handler, "_prisma_project_file", False):
            continue
        logger.removeHandler(handler)
        handler.close()


def _ensure_result_columns(ws):
    """Upgrade a result sheet to expected/actual/deviation columns."""

    def header_columns():
        return {
            str(cell.value).strip(): cell.column
            for cell in ws[1]
            if cell.value is not None and str(cell.value).strip()
        }

    headers = header_columns()
    actual_col = headers.get("实际值")
    if actual_col is None and "实际结果" in headers:
        actual_col = headers["实际结果"]
        ws.cell(1, actual_col).value = "实际值"
    if actual_col is None:
        raise ValueError(
            "check table must contain 实际值 or 实际结果 column"
        )

    if "期望值" in headers:
        expected_col = headers["期望值"]
    elif "期望结果" in headers:
        expected_col = headers["期望结果"]
        ws.cell(1, expected_col).value = "期望值"
    else:
        expected_col = actual_col
        ws.insert_cols(expected_col)
        ws.cell(1, expected_col).value = "期望值"
        actual_col += 1

    headers = header_columns()
    if "偏差" in headers:
        deviation_col = headers["偏差"]
    elif "实际值与期望值的偏差" in headers:
        deviation_col = headers["实际值与期望值的偏差"]
        ws.cell(1, deviation_col).value = "偏差"
    else:
        deviation_col = actual_col + 1
        ws.insert_cols(deviation_col)
        ws.cell(1, deviation_col).value = "偏差"

    return expected_col, actual_col, deviation_col


def write_result_to_check(
    check_file,
    case_no,
    value,
    conclusion="待比对",
    base=None,
    *,
    expected_value=None,
    deviation=None,
):
    path = resolve_path(check_file, base)
    with CHECK_LOCK:
        wb = load_workbook(path)
        ws = wb.active
        expected_col, actual_col, deviation_col = _ensure_result_columns(ws)
        headers = {
            str(cell.value).strip(): cell.column
            for cell in ws[1]
            if cell.value is not None and str(cell.value).strip()
        }
        no_col = headers.get("编号")
        con_col = headers.get("结论")
        if not no_col:
            wb.close()
            raise ValueError("check table must contain 编号 column")
        target_row = None
        for r in range(2, ws.max_row + 1):
            if str(ws.cell(r, no_col).value).strip() == str(case_no).strip():
                target_row = r
                break
        if target_row is None:
            target_row = ws.max_row + 1
            ws.cell(target_row, no_col).value = str(case_no).strip()
        ws.cell(target_row, expected_col).value = expected_value
        ws.cell(target_row, actual_col).value = value
        ws.cell(target_row, deviation_col).value = deviation
        if con_col:
            ws.cell(target_row, con_col).value = conclusion
        wb.save(path)
        wb.close()


def _run_status(value):
    """Normalize a configured run status while leaving unknown text untouched."""
    text = "".join(str(value or "").split())
    if not text:
        return ""
    aliases = {
        "运行成功": "运行成功",
        "执行成功": "运行成功",
        "成功": "运行成功",
        "通过": "运行成功",
        "passed": "运行成功",
        "success": "运行成功",
        "运行失败": "运行失败",
        "执行失败": "运行失败",
        "失败": "运行失败",
        "不通过": "运行失败",
        "failed": "运行失败",
        "fail": "运行失败",
        "已中断": "已中断",
        "中断": "已中断",
        "停止": "已中断",
    }
    return aliases.get(text.casefold(), "")


def _outcome_run_status(outcome):
    recorded = str(getattr(outcome, "actual_status", "") or "").strip()
    if recorded:
        return recorded
    if getattr(outcome, "stopped", False):
        return "已中断"
    if str(getattr(outcome, "failure_type", "")).strip() == "comparison":
        return "运行成功"
    return "运行成功" if bool(getattr(outcome, "passed", False)) else "运行失败"


def _outcome_conclusion(outcome, expected_status=""):
    if expected_status:
        return (
            "通过"
            if expected_status == _outcome_run_status(outcome)
            else "不通过"
        )
    if getattr(outcome, "stopped", False):
        return "已中断"
    if bool(getattr(outcome, "passed", False)):
        return "通过"
    if str(getattr(outcome, "failure_type", "")).strip() == "comparison":
        return "不通过"
    return "执行失败"


def read_expected_run_statuses(
    check_file,
    *,
    cases_with_checks=(),
    base=None,
):
    """Read optional expected run statuses from the result workbook."""
    path = resolve_path(check_file, base)
    checked_cases = {
        str(case_no).strip()
        for case_no in cases_with_checks
        if str(case_no).strip()
    }
    with CHECK_LOCK:
        wb = load_workbook(path, data_only=True)
        ws = wb.active
        headers = {
            str(cell.value).strip(): cell.column
            for cell in ws[1]
            if cell.value is not None and str(cell.value).strip()
        }
        no_col = headers.get("编号")
        status_col = next(
            (
                headers[name]
                for name in ("期望状态", "预期状态", "期望运行状态")
                if name in headers
            ),
            None,
        )
        statuses = {}
        if no_col and status_col:
            for row in range(2, ws.max_row + 1):
                case_no = str(ws.cell(row, no_col).value or "").strip()
                if not case_no or case_no in checked_cases:
                    continue
                status = _run_status(ws.cell(row, status_col).value)
                if status:
                    statuses[case_no] = status
        wb.close()
    return statuses


def apply_expected_run_statuses(outcomes, expected_statuses):
    """Apply expected success/failure semantics to uncompared cases."""
    for raw_case_no, raw_expected in expected_statuses.items():
        case_no = str(raw_case_no).strip()
        expected = _run_status(raw_expected)
        outcome = outcomes.get(case_no)
        if outcome is None or not expected:
            continue
        actual = _outcome_run_status(outcome)
        outcome.expected_status = expected
        outcome.actual_status = actual
        if expected == actual:
            outcome.passed = True
            outcome.failure_type = "none"
            outcome.failed_step = None
            outcome.failed_action = ""
            outcome.error_message = ""
            outcome.stopped = False
            continue
        if outcome.passed:
            outcome.passed = False
            outcome.failure_type = "status"
            if outcome.failed_step is None:
                outcome.failed_step = outcome.commands_total or None
        elif outcome.failure_type == "none":
            outcome.failure_type = "status"
        outcome.error_message = (
            f"期望状态为{expected}，实际状态为{actual}"
        )


def _prune_result_rows(ws, no_col, case_numbers):
    """Remove stale and duplicate case rows while keeping the first match."""
    allowed = set(case_numbers)
    seen = set()
    rows_to_delete = []
    for row in range(2, ws.max_row + 1):
        case_no = str(ws.cell(row, no_col).value or "").strip()
        if not case_no or case_no not in allowed or case_no in seen:
            rows_to_delete.append(row)
            continue
        seen.add(case_no)
    for row in reversed(rows_to_delete):
        ws.delete_rows(row, 1)
    return len(rows_to_delete)


def prune_result_workbook(check_file, case_numbers, base=None):
    """Keep only the supplied case rows in an existing result workbook."""
    ordered_cases = []
    for raw_case_no in case_numbers:
        case_no = str(raw_case_no).strip()
        if case_no and case_no not in ordered_cases:
            ordered_cases.append(case_no)
    if not ordered_cases:
        raise ValueError("case_numbers must contain at least one case")

    path = resolve_path(check_file, base)
    with CHECK_LOCK:
        wb = load_workbook(path)
        try:
            ws = wb.active
            headers = {
                str(cell.value).strip(): cell.column
                for cell in ws[1]
                if cell.value is not None and str(cell.value).strip()
            }
            no_col = headers.get("编号")
            if not no_col:
                raise ValueError("check table must contain 编号 column")
            removed = _prune_result_rows(ws, no_col, ordered_cases)
            wb.save(path)
        finally:
            wb.close()
    return removed


def sync_result_statuses(
    check_file,
    outcomes,
    *,
    cases_with_checks=(),
    expected_statuses=None,
    base=None,
):
    """Synchronize every executed case into the result workbook.

    Cases without ``check_output`` have no comparison values. Their
    expected/actual/deviation cells are cleared and only their run status is
    recorded. Cases with checks keep the values written by ``check_output``.
    Rows from earlier scripts and duplicate case rows are removed.
    """
    path = resolve_path(check_file, base)
    checked_cases = {
        str(case_no).strip()
        for case_no in cases_with_checks
        if str(case_no).strip()
    }
    outcome_by_case = {}
    for raw_case_no, outcome in outcomes.items():
        case_no = str(raw_case_no).strip()
        if case_no and case_no not in outcome_by_case:
            outcome_by_case[case_no] = outcome
    configured_statuses = {
        str(case_no).strip(): _run_status(status)
        for case_no, status in (expected_statuses or {}).items()
        if str(case_no).strip() and _run_status(status)
    }
    with CHECK_LOCK:
        wb = load_workbook(path)
        ws = wb.active
        expected_col, actual_col, deviation_col = _ensure_result_columns(ws)
        headers = {
            str(cell.value).strip(): cell.column
            for cell in ws[1]
            if cell.value is not None and str(cell.value).strip()
        }
        no_col = headers.get("编号")
        if not no_col:
            wb.close()
            raise ValueError("check table must contain 编号 column")
        con_col = headers.get("结论")
        if con_col is None:
            con_col = ws.max_column + 1
            ws.cell(1, con_col).value = "结论"
        expected_status_col = next(
            (
                headers[name]
                for name in ("期望状态", "预期状态", "期望运行状态")
                if name in headers
            ),
            None,
        )
        actual_status_col = next(
            (
                headers[name]
                for name in ("实际状态", "实际运行状态")
                if name in headers
            ),
            None,
        )

        _prune_result_rows(ws, no_col, outcome_by_case)
        rows = {}
        for row in range(2, ws.max_row + 1):
            case_no = str(ws.cell(row, no_col).value or "").strip()
            if case_no and case_no not in rows:
                rows[case_no] = row

        for case_no, outcome in outcome_by_case.items():
            target_row = rows.get(case_no)
            if target_row is None:
                target_row = ws.max_row + 1
                ws.cell(target_row, no_col).value = case_no
                rows[case_no] = target_row

            if case_no not in checked_cases:
                ws.cell(target_row, expected_col).value = None
                ws.cell(target_row, actual_col).value = None
                ws.cell(target_row, deviation_col).value = None

            expected_status = (
                configured_statuses.get(case_no)
                or (
                    _run_status(
                        ws.cell(target_row, expected_status_col).value
                    )
                    if expected_status_col
                    else ""
                )
            )
            conclusion = _outcome_conclusion(
                outcome,
                expected_status if case_no not in checked_cases else "",
            )
            ws.cell(target_row, con_col).value = conclusion
            if actual_status_col:
                ws.cell(
                    target_row,
                    actual_status_col,
                ).value = _outcome_run_status(outcome)

        wb.save(path)
        wb.close()
