"""批量建剧：一张输入卡生成一个用例。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from api.script_wizard import (
    ScriptWizardError,
    batch_script_paths,
    batch_size_value,
    build_batch_cases,
    dedupe_batch_case_numbers,
    normalize_batch_spec,
    split_batch_cases,
)
from software import SoftwareLibrary


class FakeProject:
    def __init__(self, root, software_key="relap5"):
        self.root = Path(root)
        self.software_key = software_key


class BatchWizardTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.temp_dir.name)
        self.source = self.base / "source"
        self.source.mkdir(parents=True)
        self.project = FakeProject(self.base / "projects" / "demo")
        (self.project.root / "inputs").mkdir(parents=True, exist_ok=True)
        self.library = SoftwareLibrary(self.base / "software-library")

    def tearDown(self):
        self.temp_dir.cleanup()

    def write_deck(self, name):
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "* test\n100 new\n1000101 1.0\n.RELAP END CARD\n",
            encoding="utf-8",
        )
        return path

    def spec(self, items, **overrides):
        data = {
            "software_key": "relap5",
            "executable": "relap5.exe",
            "output": "outdta",
            "timeout": 600,
            "prefix": "TC",
            "target_dir": "batch-20261204",
            "run_dir_template": "test_cases/{case}",
            "inputs": items,
        }
        data.update(overrides)
        return data

    def test_single_card_rows(self):
        path = self.write_deck("a1.i")
        cases = build_batch_cases(
            self.spec([{"source": str(path)}]), self.project, self.library
        )
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0]["no"], "TC-A1")
        self.assertEqual(
            cases[0]["rows"],
            [
                ["test_cases/TC-A1", "folder_prep", "TC-A1",
                 "batch-20261204/a1.i", "relap5.exe", "", ""],
                ["test_cases/TC-A1", "run_software", "relap5.exe",
                 "relap5", "a1.i", "outdta", "600"],
            ],
        )

    def test_check_rows(self):
        path = self.write_deck("a1.i")
        cases = build_batch_cases(
            self.spec([{
                "source": str(path),
                "checks": [
                    {"target": "p@100010000", "value": "1.0E+05"},
                    {"keyword": "tempf@100010000", "expected": "500.0"},
                ],
            }]),
            self.project,
            self.library,
        )
        self.assertEqual([row[1] for row in cases[0]["rows"]], [
            "folder_prep", "run_software", "check_output", "check_output",
        ])
        self.assertEqual(cases[0]["rows"][2][3:6], [
            "p@100010000", "1.0E+05", "relap5",
        ])
        self.assertEqual(cases[0]["rows"][3][3:6], [
            "tempf@100010000", "500.0", "relap5",
        ])

    def test_duplicate_case_numbers_get_suffix(self):
        first = self.write_deck("x/a1.i")
        second = self.write_deck("y/a1.i")
        cases = build_batch_cases(
            self.spec([
                {"source": str(first), "relative_name": "x/a1.i"},
                {"source": str(second), "relative_name": "y/a1.i"},
            ]),
            self.project,
            self.library,
        )
        self.assertEqual([case["no"] for case in cases], ["TC-A1", "TC-A1-2"])
        self.assertEqual(
            [case["rows"][0][3] for case in cases],
            ["batch-20261204/x/a1.i", "batch-20261204/y/a1.i"],
        )

    def test_chinese_stem_falls_back_to_number(self):
        path = self.write_deck("工况1.i")
        cases = build_batch_cases(
            self.spec([{"source": str(path)}]), self.project, self.library
        )
        self.assertEqual(cases[0]["no"], "TC-01")

    def test_manual_case_number_is_sanitized_and_unique(self):
        first = self.write_deck("a1.i")
        second = self.write_deck("a2.i")
        cases = build_batch_cases(
            self.spec([
                {"source": str(first), "case_no": "A/B"},
                {"source": str(second), "case_no": "A:B"},
            ]),
            self.project,
            self.library,
        )
        self.assertEqual([case["no"] for case in cases], ["A-B", "A-B-2"])

    def test_check_without_expected_value_is_rejected(self):
        path = self.write_deck("a1.i")
        with self.assertRaisesRegex(ScriptWizardError, "缺少期望值"):
            build_batch_cases(
                self.spec([{
                    "source": str(path),
                    "checks": [{"target": "p@100010000"}],
                }]),
                self.project,
                self.library,
            )

    def test_scan_metadata_is_preserved_for_report(self):
        path = self.write_deck("a1.i")
        data = normalize_batch_spec(
            self.spec([{
                "source": str(path),
                "status": "ready",
                "format": "RELAP5",
                "lines": 4,
                "duplicate_of": "a0.i",
                "warnings": ["内容与 a0.i 重复"],
            }]),
            self.project,
            self.library,
        )
        item = data["items"][0]
        self.assertEqual(item["status"], "ready")
        self.assertEqual(item["format"], "RELAP5")
        self.assertEqual(item["lines"], 4)
        self.assertEqual(item["duplicate_of"], "a0.i")
        self.assertEqual(item["warnings"], ["内容与 a0.i 重复"])

    def test_append_renames_conflicting_case_and_run_dir(self):
        path = self.write_deck("a1.i")
        data = normalize_batch_spec(
            self.spec([{"source": str(path), "case_no": "TC-A1"}]),
            self.project,
            self.library,
        )
        cases = build_batch_cases(self.spec([{"source": str(path)}]), self.project, self.library)
        cases[0]["no"] = "TC-A1"
        renamed = dedupe_batch_case_numbers(
            cases, ["TC-A1"], data["run_dir_template"]
        )
        self.assertEqual(renamed, [{"from": "TC-A1", "to": "TC-A1-2"}])
        self.assertEqual(cases[0]["no"], "TC-A1-2")
        self.assertEqual(cases[0]["rows"][0][0], "test_cases/TC-A1-2")
        self.assertEqual(cases[0]["rows"][0][2], "TC-A1-2")

    def test_batch_limit_is_enforced(self):
        items = [{"input_card": "a.i"} for _ in range(201)]
        with self.assertRaisesRegex(ScriptWizardError, "最多"):
            normalize_batch_spec(self.spec(items), self.project, self.library)

    def test_multiple_items_require_case_placeholder(self):
        first = self.write_deck("a1.i")
        second = self.write_deck("a2.i")
        with self.assertRaisesRegex(ScriptWizardError, r"\{case\}"):
            normalize_batch_spec(
                self.spec(
                    [{"source": str(first)}, {"source": str(second)}],
                    run_dir_template="test_cases/fixed",
                ),
                self.project,
                self.library,
            )

    def test_target_dir_cannot_escape_inputs(self):
        path = self.write_deck("a1.i")
        with self.assertRaisesRegex(ScriptWizardError, "相对路径"):
            normalize_batch_spec(
                self.spec([{"source": str(path)}], target_dir="../outside"),
                self.project,
                self.library,
            )

    def test_existing_input_card_can_be_used_without_source(self):
        cases = build_batch_cases(
            self.spec([{
                "input_card": "existing.i",
                "case_no": "TC-X",
            }]),
            self.project,
            self.library,
        )
        self.assertEqual(cases[0]["rows"][0][3], "existing.i")
        self.assertEqual(cases[0]["rows"][1][4], "existing.i")

    def test_run_software_uses_basename_for_nested_card(self):
        path = self.write_deck("nested/a1.i")
        cases = build_batch_cases(
            self.spec([{
                "source": str(path),
                "relative_name": "nested/a1.i",
            }]),
            self.project,
            self.library,
        )
        self.assertEqual(cases[0]["rows"][0][3], "batch-20261204/nested/a1.i")
        self.assertEqual(cases[0]["rows"][1][4], "a1.i")

    def test_split_batch_cases_respects_size(self):
        cases = [{"no": f"TC-{index}"} for index in range(5)]
        chunks = split_batch_cases(cases, 2)
        self.assertEqual([len(chunk) for chunk in chunks], [2, 2, 1])
        self.assertEqual(len(split_batch_cases(cases, 0)), 1)
        self.assertEqual(len(split_batch_cases(cases, 10)), 1)
        self.assertEqual(split_batch_cases([], 2), [])

    def test_batch_script_paths_supports_suffix_and_placeholder(self):
        self.assertEqual(
            batch_script_paths("data/batch.xlsx", 5, 2),
            [
                "data/batch-01.xlsx",
                "data/batch-02.xlsx",
                "data/batch-03.xlsx",
            ],
        )
        self.assertEqual(
            batch_script_paths("data/batch_{batch}.xlsx", 5, 0),
            ["data/batch_01.xlsx"],
        )
        with self.assertRaisesRegex(ScriptWizardError, "不能为空"):
            batch_script_paths("", 5, 2)

    def test_batch_size_value_is_bounded(self):
        self.assertEqual(batch_size_value(""), 0)
        self.assertEqual(batch_size_value("20"), 20)
        with self.assertRaisesRegex(ScriptWizardError, "每批用例数"):
            batch_size_value("201")


if __name__ == "__main__":
    unittest.main()
