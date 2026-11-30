from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import yaml
from openpyxl import Workbook, load_workbook

from common.run_context import normalize_path, path_key
from common.results import write_check_record
from common.util_prisma import release_log_file
from run_prisma.executor import _reset_case_run_dir, execute_testcase


CASES = ("TC-PAR-01", "TC-PAR-02", "TC-PAR-03", "TC-PAR-04")
STEPS_PER_CASE = 4


def write_parallel_project(root: Path, run_dirs: dict[str, str]) -> Path:
    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)

    script = data_dir / "test_data.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "testcase"
    sheet.append(
        [
            "编号",
            "运行目录",
            "action",
            "object",
            "参数1",
            "参数2",
            "参数3",
            "参数4",
        ]
    )
    for case_no in CASES:
        for index in range(1, STEPS_PER_CASE + 1):
            sheet.append(
                [
                    case_no,
                    run_dirs[case_no],
                    f"fake_step_{index}",
                    "",
                    "",
                    "",
                    "",
                    "",
                ]
            )
    workbook.save(script)
    workbook.close()

    check = data_dir / "test_check.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["编号", "期望值", "实际值", "偏差", "结论"])
    for case_no in CASES:
        sheet.append([case_no, None, None, None, None])
    workbook.save(check)
    workbook.close()

    config = {
        "dataConfigPath": "data/test_data.xlsx",
        "checkConfigPath": "data/test_check.xlsx",
        "inputsDir": "inputs",
        "testCasesDir": "test_cases",
        "logDir": "log",
        "softwareType": "relap5",
        "maxWorkers": 4,
        "runMode": "simulate",
    }
    (root / "config.yaml").write_text(
        yaml.safe_dump(config, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return script


class ParallelExecutorTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="prisma-parallel-")
        self.root = Path(self.temp_dir.name) / "project"

    def tearDown(self):
        release_log_file()
        self.temp_dir.cleanup()

    @unittest.skipUnless(os.name == "nt", "Windows path normalization")
    def test_windows_extended_path_has_same_identity(self):
        self.root.mkdir(parents=True)
        extended = Path(f"\\\\?\\{self.root.resolve()}")

        self.assertEqual(path_key(extended), path_key(self.root))
        self.assertFalse(str(normalize_path(extended)).startswith("\\\\?\\"))

    def test_open_run_directory_is_kept_but_stale_contents_are_removed(self):
        run_dir = self.root / "test_cases" / "CASE-OPEN"
        stale = run_dir / "old-results" / "old.dat"
        stale.parent.mkdir(parents=True)
        stale.write_text("stale result", encoding="utf-8")
        real_rmdir = os.rmdir

        def fake_rmdir(path):
            if path_key(Path(path)) == path_key(run_dir):
                raise PermissionError(13, "directory is open", str(path))
            return real_rmdir(path)

        with patch("run_prisma.executor.os.rmdir", side_effect=fake_rmdir):
            _reset_case_run_dir(run_dir, self.root)

        self.assertTrue(run_dir.is_dir())
        self.assertFalse(stale.exists())

    def test_four_distinct_run_dirs_execute_in_parallel(self):
        run_dirs = {
            case_no: f"CASE-{index}"
            for index, case_no in enumerate(CASES, start=1)
        }
        write_parallel_project(self.root, run_dirs)
        check_path = self.root / "data" / "test_check.xlsx"
        workbook = load_workbook(check_path)
        sheet = workbook.active
        for row in range(2, len(CASES) + 2):
            for column in range(2, 5):
                sheet.cell(row, column).value = "stale"
        sheet.append(["STARTER-001", "old", "old", "old", "通过"])
        sheet.append(["STARTER-002", "old", "old", "old", "通过"])
        workbook.save(check_path)
        workbook.close()
        first_step_barrier = threading.Barrier(len(CASES))
        calls = Counter()
        calls_lock = threading.Lock()

        def fake_execute(command, context=None):
            case_no = str(command[0])
            action = str(command[2])
            if action == "fake_step_1":
                first_step_barrier.wait(timeout=5)
            with calls_lock:
                calls[case_no] += 1
            time.sleep(0.02)
            return True

        with patch("run_prisma.executor.execute_command", side_effect=fake_execute):
            summary = execute_testcase(
                project_root=self.root,
                max_workers=4,
                return_summary=True,
            )

        self.assertEqual(
            summary.results,
            {case_no: True for case_no in CASES},
            summary.outcomes,
        )
        self.assertEqual(
            calls,
            Counter({case_no: STEPS_PER_CASE for case_no in CASES}),
        )
        for outcome in summary.outcomes.values():
            self.assertEqual(outcome.commands_completed, STEPS_PER_CASE)

        workbook = load_workbook(
            check_path,
            data_only=True,
        )
        rows = list(workbook.active.iter_rows(values_only=True))
        workbook.close()
        self.assertEqual(
            [str(row[0]) for row in rows[1:]],
            list(CASES),
        )
        result_rows = {str(row[0]): row[1:] for row in rows[1:]}
        self.assertEqual(
            result_rows,
            {
                case_no: (None, None, None, "通过")
                for case_no in CASES
            },
        )

    def test_case_without_check_is_written_as_execution_failure(self):
        run_dirs = {
            case_no: f"CASE-{index}"
            for index, case_no in enumerate(CASES, start=1)
        }
        write_parallel_project(self.root, run_dirs)

        def fake_execute(command, context=None):
            return str(command[0]) != "TC-PAR-02"

        with patch("run_prisma.executor.execute_command", side_effect=fake_execute):
            summary = execute_testcase(
                project_root=self.root,
                max_workers=4,
                return_summary=True,
            )

        self.assertFalse(summary.results["TC-PAR-02"])
        workbook = load_workbook(
            self.root / "data" / "test_check.xlsx",
            data_only=True,
        )
        rows = list(workbook.active.iter_rows(values_only=True))
        workbook.close()
        result_rows = {str(row[0]): row[1:] for row in rows[1:]}
        self.assertEqual(
            result_rows["TC-PAR-02"],
            (None, None, None, "执行失败"),
        )
        self.assertEqual(
            result_rows["TC-PAR-01"],
            (None, None, None, "通过"),
        )

    def test_all_check_output_steps_run_after_comparison_failure(self):
        data_dir = self.root / "data"
        data_dir.mkdir(parents=True)
        check_keys = [
            "p@304010000",
            "tempf@304010000",
            "p@364010000",
            "tempf@364010000",
        ]

        script = data_dir / "test_data.xlsx"
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "testcase"
        sheet.append(
            [
                "编号",
                "运行目录",
                "action",
                "object",
                "参数1",
                "参数2",
                "参数3",
                "参数4",
            ]
        )
        for key in check_keys:
            sheet.append(
                [
                    "sys-001",
                    "sys-001",
                    "check_output",
                    "outdta",
                    key,
                    "0",
                    "nusolsyslmr",
                    None,
                ]
            )
        workbook.save(script)
        workbook.close()

        check = data_dir / "test_check.xlsx"
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(["编号", "期望值", "实际值", "偏差", "结论"])
        sheet.append(["sys-001", None, None, None, None])
        workbook.save(check)
        workbook.close()

        config = {
            "dataConfigPath": "data/test_data.xlsx",
            "checkConfigPath": "data/test_check.xlsx",
            "inputsDir": "inputs",
            "testCasesDir": "test_cases",
            "logDir": "log",
            "softwareType": "nusolsyslmr",
            "maxWorkers": 1,
            "runMode": "simulate",
        }
        (self.root / "config.yaml").write_text(
            yaml.safe_dump(config, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )

        calls = []

        def fake_execute(command, context=None):
            key = str(command[4])
            run_dir = self.root / "test_cases" / str(command[1])
            calls.append(key)
            write_check_record(
                run_dir,
                {
                    "case_no": "sys-001",
                    "status": "failed",
                    "passed": False,
                    "key": key,
                    "comparison": {"max_relative_error": 0.1},
                },
            )
            return False

        with patch(
            "run_prisma.executor.execute_command",
            side_effect=fake_execute,
        ):
            summary = execute_testcase(
                project_root=self.root,
                max_workers=1,
                return_summary=True,
            )

        self.assertEqual(calls, check_keys)
        outcome = summary.outcomes["sys-001"]
        self.assertFalse(outcome.passed)
        self.assertEqual(outcome.failure_type, "comparison")
        self.assertEqual(outcome.failed_step, 1)
        self.assertEqual(outcome.failed_action, "check_output")
        self.assertEqual(outcome.commands_completed, len(check_keys))
        self.assertIn("4 个结果检查不通过", outcome.error_message)

    def test_expected_failure_status_controls_uncompared_case_conclusion(self):
        run_dirs = {
            case_no: f"CASE-{index}"
            for index, case_no in enumerate(CASES, start=1)
        }
        write_parallel_project(self.root, run_dirs)
        check_path = self.root / "data" / "test_check.xlsx"
        workbook = load_workbook(check_path)
        sheet = workbook.active
        sheet.cell(1, 6).value = "期望状态"
        sheet.cell(2, 6).value = "运行失败"
        workbook.save(check_path)
        workbook.close()

        def fake_execute(command, context=None):
            return str(command[0]) != "TC-PAR-01"

        with patch("run_prisma.executor.execute_command", side_effect=fake_execute):
            summary = execute_testcase(
                project_root=self.root,
                max_workers=4,
                return_summary=True,
            )

        self.assertTrue(summary.results["TC-PAR-01"])
        self.assertEqual(summary.exit_code, 0)
        self.assertTrue(summary.outcomes["TC-PAR-01"].passed)
        self.assertEqual(
            summary.outcomes["TC-PAR-01"].expected_status,
            "运行失败",
        )
        self.assertEqual(
            summary.outcomes["TC-PAR-01"].actual_status,
            "运行失败",
        )
        self.assertIsNone(summary.outcomes["TC-PAR-01"].failed_step)
        self.assertEqual(summary.outcomes["TC-PAR-01"].failed_action, "")
        self.assertEqual(summary.outcomes["TC-PAR-01"].error_message, "")
        workbook = load_workbook(check_path, data_only=True)
        rows = list(workbook.active.iter_rows(values_only=True))
        workbook.close()
        result_rows = {str(row[0]): row[1:] for row in rows[1:]}
        self.assertEqual(
            result_rows["TC-PAR-01"],
            (None, None, None, "通过", "运行失败"),
        )

    def test_unexpected_success_is_reported_as_status_mismatch(self):
        run_dirs = {
            case_no: f"CASE-{index}"
            for index, case_no in enumerate(CASES, start=1)
        }
        write_parallel_project(self.root, run_dirs)
        check_path = self.root / "data" / "test_check.xlsx"
        workbook = load_workbook(check_path)
        sheet = workbook.active
        sheet.cell(1, 6).value = "期望状态"
        sheet.cell(2, 6).value = "运行失败"
        workbook.save(check_path)
        workbook.close()

        with patch("run_prisma.executor.execute_command", return_value=True):
            summary = execute_testcase(
                project_root=self.root,
                max_workers=4,
                return_summary=True,
            )

        self.assertFalse(summary.results["TC-PAR-01"])
        self.assertEqual(summary.exit_code, 1)
        self.assertFalse(summary.execution_failed)
        self.assertFalse(summary.comparison_failed)
        outcome = summary.outcomes["TC-PAR-01"]
        self.assertEqual(outcome.failure_type, "status")
        self.assertEqual(outcome.expected_status, "运行失败")
        self.assertEqual(outcome.actual_status, "运行成功")

        workbook = load_workbook(check_path, data_only=True)
        rows = list(workbook.active.iter_rows(values_only=True))
        workbook.close()
        self.assertEqual(
            rows[1][1:],
            (None, None, None, "不通过", "运行失败"),
        )

    def test_shared_run_dir_is_serialized_so_no_steps_are_lost(self):
        shared_dir = "CASE-SHARED"
        write_parallel_project(
            self.root,
            {case_no: shared_dir for case_no in CASES},
        )
        calls = Counter()
        state_lock = threading.Lock()
        active = 0
        max_active = 0

        def fake_execute(command, context=None):
            nonlocal active, max_active
            case_no = str(command[0])
            with state_lock:
                active += 1
                max_active = max(max_active, active)
            try:
                time.sleep(0.03)
                with state_lock:
                    calls[case_no] += 1
                return True
            finally:
                with state_lock:
                    active -= 1

        with patch("run_prisma.executor.execute_command", side_effect=fake_execute):
            summary = execute_testcase(
                project_root=self.root,
                max_workers=4,
                return_summary=True,
            )

        self.assertEqual(max_active, 1)
        self.assertEqual(summary.results, {case_no: True for case_no in CASES})
        self.assertEqual(
            calls,
            Counter({case_no: STEPS_PER_CASE for case_no in CASES}),
        )
        for outcome in summary.outcomes.values():
            self.assertEqual(outcome.commands_completed, STEPS_PER_CASE)


if __name__ == "__main__":
    unittest.main()
