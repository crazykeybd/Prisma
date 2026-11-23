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
from openpyxl import Workbook

from common.run_context import normalize_path, path_key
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
