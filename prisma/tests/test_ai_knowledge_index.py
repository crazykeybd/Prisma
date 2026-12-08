from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path

from ai.knowledge_index import search_project_knowledge


class KnowledgeIndexTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="prisma-knowledge-")
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)

    def test_text_search_returns_path_lines_hash_category_and_excerpt(self) -> None:
        path = self.root / "docs" / "design.md"
        path.parent.mkdir(parents=True)
        content = "# 设计说明\n\n压力边界必须覆盖启动和关闭阶段。\n"
        path.write_text(content, encoding="utf-8")

        result = search_project_knowledge(
            self.root,
            "压力边界",
            category="docs",
        )

        self.assertTrue(result["ok"])
        self.assertEqual(result["category"], "docs")
        evidence = result["results"][0]
        self.assertEqual(evidence["path"], "docs/design.md")
        self.assertEqual(evidence["start_line"], 1)
        self.assertEqual(evidence["end_line"], 3)
        self.assertEqual(evidence["category"], "docs")
        self.assertEqual(evidence["category_label"], "规范与文档")
        self.assertEqual(
            evidence["sha256"],
            hashlib.sha256(path.read_bytes()).hexdigest(),
        )
        self.assertIn("压力边界", evidence["excerpt"])
        self.assertLessEqual(len(evidence["excerpt"]), 900)

    def test_category_filter_and_limit_are_applied(self) -> None:
        (self.root / "docs").mkdir()
        (self.root / "inputs").mkdir()
        (self.root / "docs" / "a.md").write_text(
            "共享关键字 alpha\n",
            encoding="utf-8",
        )
        (self.root / "docs" / "b.md").write_text(
            "共享关键字 alpha\n",
            encoding="utf-8",
        )
        (self.root / "inputs" / "case.i").write_text(
            "共享关键字 alpha\n",
            encoding="utf-8",
        )

        docs = search_project_knowledge(
            self.root,
            "共享关键字",
            category="docs",
            limit=1,
        )
        self.assertEqual(len(docs["results"]), 1)
        self.assertEqual(docs["results"][0]["category"], "docs")

        inputs = search_project_knowledge(
            self.root,
            "共享关键字",
            category="inputs",
        )
        self.assertEqual(
            [item["path"] for item in inputs["results"]],
            ["inputs/case.i"],
        )

    def test_sensitive_and_hidden_files_are_not_indexed(self) -> None:
        (self.root / "docs").mkdir()
        (self.root / ".prisma" / "ai").mkdir(parents=True)
        (self.root / "docs" / "design.md").write_text(
            "searchable marker\n",
            encoding="utf-8",
        )
        sensitive_files = {
            ".env": "searchable marker\n",
            ".prisma/ai/model_calls.jsonl": "searchable marker\n",
            "docs/credentials.json": "searchable marker\n",
            "docs/api_key.txt": "searchable marker\n",
        }
        for relative, content in sensitive_files.items():
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

        result = search_project_knowledge(self.root, "searchable marker")
        paths = [item["path"] for item in result["results"]]
        self.assertEqual(paths, ["docs/design.md"])

    def test_xlsx_content_is_searchable(self) -> None:
        from openpyxl import Workbook

        results_dir = self.root / "results"
        results_dir.mkdir()
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "边界结果"
        sheet.append(["变量", "期望"])
        sheet.append(["L40:2@40", "压力边界通过"])
        workbook.save(results_dir / "run.xlsx")

        result = search_project_knowledge(
            self.root,
            "压力边界通过",
            category="results",
        )

        self.assertTrue(result["results"])
        evidence = result["results"][0]
        self.assertEqual(evidence["path"], "results/run.xlsx")
        self.assertEqual(evidence["category"], "results")
        self.assertIn("压力边界通过", evidence["excerpt"])

    def test_empty_query_returns_empty_payload(self) -> None:
        result = search_project_knowledge(self.root, "   ")
        self.assertEqual(
            result,
            {
                "ok": True,
                "query": "",
                "results": [],
                "indexed_files": 0,
                "indexed_chunks": 0,
            },
        )


if __name__ == "__main__":
    unittest.main()
