"""批量导入输入卡：扫描、哈希、归档和报告。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from openpyxl import Workbook

from common.input_batch import (
    InputBatchError,
    copy_batch_inputs,
    list_batch_reports,
    normalize_relative_name,
    parse_batch_manifest,
    rollback_batch,
    scan_batch_inputs,
    write_batch_report,
)


class FakeProject:
    def __init__(self, root):
        self.root = Path(root)


class InputBatchTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.temp_dir.name)
        self.source = self.base / "source"
        self.source.mkdir(parents=True)
        self.project = FakeProject(self.base / "projects" / "demo")
        (self.project.root / "inputs").mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self.temp_dir.cleanup()

    def write(self, name, text):
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def deck(self, name="a.i"):
        return self.write(
            name,
            "* test\n100 new\n1000101 1.0\n.RELAP END CARD\n",
        )

    def test_scan_folder_returns_metadata(self):
        self.deck("a.i")
        self.write("nested/b.txt", "L1 1.0\nL2 2.0\n")
        result = scan_batch_inputs(folder=self.source)
        self.assertEqual(result["counts"]["total"], 2)
        self.assertTrue(all(item["status"] == "ready" for item in result["items"]))
        item = next(item for item in result["items"] if item["name"] == "a.i")
        self.assertEqual(item["relative_name"], "a.i")
        self.assertEqual(len(item["hash"]), 64)
        self.assertEqual(item["format"], "RELAP5 卡格式")
        self.assertGreater(item["lines"], 0)

    def test_scan_ignores_hidden_and_unsupported_files(self):
        self.deck("a.i")
        self.write(".hidden.i", "100 new\n")
        self.write("notes.md", "# notes\n")
        result = scan_batch_inputs(folder=self.source, recursive=True)
        self.assertEqual([item["name"] for item in result["items"]], ["a.i"])

    def test_scan_marks_duplicate_content(self):
        self.deck("a.i")
        self.deck("b.i")
        result = scan_batch_inputs(folder=self.source)
        duplicate = next(item for item in result["items"] if item["name"] == "b.i")
        self.assertEqual(duplicate["duplicate_of"], "a.i")
        self.assertTrue(any("重复" in warning for warning in duplicate["warnings"]))

    def test_scan_isolates_empty_file(self):
        self.deck("a.i")
        self.write("empty.i", "")
        result = scan_batch_inputs(folder=self.source)
        empty = next(item for item in result["items"] if item["name"] == "empty.i")
        self.assertEqual(empty["status"], "error")
        self.assertIn("空文件", empty["warnings"])

    def test_scan_rejects_more_than_limit(self):
        paths = []
        for index in range(3):
            paths.append(str(self.deck(f"a{index}.i")))
        with self.assertRaisesRegex(InputBatchError, "最多"):
            scan_batch_inputs(paths=paths, max_files=2)

    def test_windows_reserved_name_is_prefixed(self):
        self.assertEqual(normalize_relative_name("CON.i"), "_CON.i")
        self.assertEqual(
            normalize_relative_name("nested/LPT1"),
            "nested/_LPT1",
        )

    def test_manifest_csv_supports_project_card_and_external_source(self):
        project_card = self.project.root / "inputs" / "batch" / "a.i"
        project_card.parent.mkdir(parents=True)
        project_card.write_text("100 new\n", encoding="utf-8")
        external = self.write("b.i", "200 new\n")
        external_rel = external.relative_to(self.base).as_posix()
        manifest = self.base / "manifest.csv"
        manifest.write_text(
            "input_card,case_no,enabled,checks\n"
            "batch/a.i,TC-A1,1,p@1=1.0;tempf@1=500\n"
            f"{external_rel},TC-B2,0,\n",
            encoding="utf-8-sig",
        )
        result = parse_batch_manifest(manifest, self.project)
        self.assertEqual(result["counts"]["total"], 2)
        first = result["items"][0]
        self.assertEqual(first["input_card"], "batch/a.i")
        self.assertEqual(first["relative_name"], "batch/a.i")
        self.assertEqual(len(first["checks"]), 2)
        second = result["items"][1]
        self.assertTrue(second["source"].endswith("b.i"))
        self.assertFalse(second["enabled"])

    def test_manifest_xlsx_merges_long_format_checks(self):
        source = self.write("b.i", "200 new\n")
        source_rel = source.relative_to(self.base).as_posix()
        manifest = self.base / "manifest.xlsx"
        wb = Workbook()
        ws = wb.active
        ws.append(["source", "case_no", "keyword", "expected"])
        ws.append([source_rel, "TC-B2", "p@1", "1.0"])
        ws.append([source_rel, "TC-B2", "tempf@1", "500"])
        wb.save(manifest)
        wb.close()
        result = parse_batch_manifest(manifest, self.project)
        self.assertEqual(result["counts"]["total"], 1)
        self.assertEqual(len(result["items"][0]["checks"]), 2)
        self.assertEqual(result["items"][0]["case_no"], "TC-B2")

    def test_manifest_rejects_missing_header_and_reports_bad_rows(self):
        bad_header = self.base / "bad.csv"
        bad_header.write_text("foo,bar\n1,2\n", encoding="utf-8")
        with self.assertRaisesRegex(InputBatchError, "input_card/source"):
            parse_batch_manifest(bad_header, self.project)

        missing = self.base / "missing.csv"
        missing.write_text(
            "input_card,case_no\nnot-there.i,TC-X\n",
            encoding="utf-8",
        )
        result = parse_batch_manifest(missing, self.project)
        self.assertEqual(result["items"][0]["status"], "error")
        self.assertIn("不存在", result["items"][0]["warnings"][0])

    def test_manifest_rejects_more_than_limit(self):
        manifest = self.base / "too-many.csv"
        rows = ["input_card,case_no"]
        rows.extend(f"missing-{index}.i,TC-{index}" for index in range(201))
        manifest.write_text("\n".join(rows), encoding="utf-8")
        with self.assertRaisesRegex(InputBatchError, "最多导入 200 张"):
            parse_batch_manifest(manifest, self.project)

    def test_copy_copies_and_returns_input_card(self):
        self.deck("a.i")
        scan = scan_batch_inputs(folder=self.source)
        result = copy_batch_inputs(
            self.project, scan["items"], "batch-20261204"
        )
        item = result["items"][0]
        self.assertEqual(item["action"], "copied")
        self.assertEqual(item["input_card"], "batch-20261204/a.i")
        target = self.project.root / "inputs" / item["input_card"]
        self.assertTrue(target.is_file())
        self.assertEqual(result["counts"]["copied"], 1)

    def test_copy_reuses_same_content(self):
        self.deck("a.i")
        target_dir = self.project.root / "inputs" / "batch-20261204"
        target_dir.mkdir(parents=True)
        (target_dir / "a.i").write_bytes((self.source / "a.i").read_bytes())
        scan = scan_batch_inputs(folder=self.source)
        result = copy_batch_inputs(
            self.project, scan["items"], "batch-20261204"
        )
        self.assertEqual(result["items"][0]["action"], "reuse")
        self.assertEqual(result["counts"]["copied"], 0)

    def test_copy_renames_conflict(self):
        self.deck("a.i")
        target_dir = self.project.root / "inputs" / "batch-20261204"
        target_dir.mkdir(parents=True)
        (target_dir / "a.i").write_text("different", encoding="utf-8")
        scan = scan_batch_inputs(folder=self.source)
        result = copy_batch_inputs(
            self.project, scan["items"], "batch-20261204"
        )
        item = result["items"][0]
        self.assertEqual(item["action"], "renamed")
        self.assertEqual(item["input_card"], "batch-20261204/a-2.i")
        self.assertTrue((self.project.root / "inputs" / item["input_card"]).is_file())

    def test_copy_rejects_target_traversal(self):
        self.deck("a.i")
        scan = scan_batch_inputs(folder=self.source)
        with self.assertRaises(InputBatchError):
            copy_batch_inputs(self.project, scan["items"], "../outside")

    def test_write_report_creates_manifest_and_csv(self):
        self.deck("a.i")
        scan = scan_batch_inputs(folder=self.source)
        copied = copy_batch_inputs(
            self.project, scan["items"], "batch-20261204"
        )
        report = write_batch_report(
            self.project,
            "batch-test",
            {"items": copied["items"], "target_dir": copied["target_dir"]},
        )
        self.assertTrue((self.project.root / report["manifest"]).is_file())
        self.assertTrue((self.project.root / report["csv"]).is_file())
        text = (self.project.root / report["csv"]).read_text(encoding="utf-8-sig")
        self.assertIn("a.i", text)
        self.assertIn("batch-20261204/a.i", text)

    def test_list_and_rollback_batch_restores_script_and_inputs(self):
        self.deck("a.i")
        scan = scan_batch_inputs(folder=self.source)
        copied = copy_batch_inputs(
            self.project, scan["items"], "batch-20261204"
        )
        script = self.project.root / "data" / "batch.xlsx"
        script.parent.mkdir(parents=True)
        backup = script.with_name("batch.xlsx.bak-test")
        script.write_text("new script", encoding="utf-8")
        backup.write_text("old script", encoding="utf-8")
        report = write_batch_report(
            self.project,
            "batch-20261204-120000-abcdef",
            {
                "kind": "script",
                "script": "data/batch.xlsx",
                "backup": "data/batch.xlsx.bak-test",
                "script_existed": True,
                "created": ["inputs/batch-20261204/a.i"],
                "items": copied["items"],
            },
        )
        listed = list_batch_reports(self.project)
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["batches"][0]["kind"], "script")
        self.assertFalse(listed["batches"][0]["rolled_back"])

        result = rollback_batch(self.project, "batch-20261204-120000-abcdef")
        self.assertEqual(result["deleted_inputs"], ["inputs/batch-20261204/a.i"])
        self.assertEqual(result["restored_script"], "data/batch.xlsx")
        self.assertEqual(script.read_text(encoding="utf-8"), "old script")
        self.assertFalse((self.project.root / "inputs" / "batch-20261204" / "a.i").exists())
        self.assertTrue((self.project.root / report["directory"] / "rollback.json").is_file())
        self.assertTrue(list_batch_reports(self.project)["batches"][0]["rolled_back"])
        with self.assertRaisesRegex(InputBatchError, "已经回滚"):
            rollback_batch(self.project, "batch-20261204-120000-abcdef")

    def test_rollback_restores_multiple_scripts(self):
        self.deck("a.i")
        scan = scan_batch_inputs(folder=self.source)
        copied = copy_batch_inputs(
            self.project, scan["items"], "batch-20261204"
        )
        first = self.project.root / "data" / "batch-01.xlsx"
        second = self.project.root / "data" / "batch-02.xlsx"
        first.parent.mkdir(parents=True)
        first.write_text("new first", encoding="utf-8")
        second.write_text("new second", encoding="utf-8")
        backup = first.with_name("batch-01.xlsx.bak-test")
        backup.write_text("old first", encoding="utf-8")
        report = write_batch_report(
            self.project,
            "batch-20261204-120002-abcdef",
            {
                "kind": "script",
                "script": "",
                "scripts": [
                    {
                        "path": "data/batch-01.xlsx",
                        "backup": "data/batch-01.xlsx.bak-test",
                        "existed": True,
                        "case_count": 2,
                    },
                    {
                        "path": "data/batch-02.xlsx",
                        "backup": "",
                        "existed": False,
                        "case_count": 1,
                    },
                ],
                "created": ["inputs/batch-20261204/a.i"],
                "items": copied["items"],
            },
        )
        listed = list_batch_reports(self.project)["batches"][0]
        self.assertEqual(listed["script_count"], 2)
        result = rollback_batch(
            self.project, "batch-20261204-120002-abcdef"
        )
        self.assertEqual(
            result["restored_scripts"], ["data/batch-01.xlsx"]
        )
        self.assertEqual(
            result["removed_scripts"], ["data/batch-02.xlsx"]
        )
        self.assertEqual(first.read_text(encoding="utf-8"), "old first")
        self.assertFalse(second.exists())
        self.assertFalse(
            (self.project.root / "inputs" / "batch-20261204" / "a.i").exists()
        )
        self.assertTrue(
            (self.project.root / report["directory"] / "rollback.json").is_file()
        )

    def test_rollback_keeps_modified_input_card(self):
        self.deck("a.i")
        scan = scan_batch_inputs(folder=self.source)
        copied = copy_batch_inputs(
            self.project, scan["items"], "batch-20261204"
        )
        write_batch_report(
            self.project,
            "batch-20261204-120001-abcdef",
            {
                "kind": "inputs-only",
                "created": ["inputs\\batch-20261204\\a.i"],
                "items": copied["items"],
            },
        )
        target = self.project.root / "inputs" / "batch-20261204" / "a.i"
        target.write_text("changed after import", encoding="utf-8")
        result = rollback_batch(self.project, "batch-20261204-120001-abcdef")
        self.assertEqual(result["deleted_inputs"], [])
        self.assertEqual(result["skipped_inputs"], ["inputs/batch-20261204/a.i"])
        self.assertTrue(target.is_file())


if __name__ == "__main__":
    unittest.main()
