from __future__ import annotations

import http.client
import json
import tempfile
import threading
import zipfile
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from ai.context_refs import (
    MAX_PREVIEW_CHARS,
    ContextReferenceError,
    classify_reference,
    context_categories,
    parse_references,
    resolve_reference,
    search_references,
)
from api import server
from project_store import ProjectStore
from software import SoftwareLibrary


class ContextReferenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="prisma-ai-refs-")
        self.addCleanup(self.temp_dir.cleanup)
        self.base = Path(self.temp_dir.name)
        self.library = SoftwareLibrary(self.base / "software-library")
        self.store = ProjectStore(
            self.base / "projects",
            software_library=self.library,
            workspace_root=self.base / "workspace",
        )
        self.project = self.store.create("context-refs", "nusolsyslmr")
        self.store.set_active(self.project.id)
        (self.project.root / "notes.txt").write_text("hello agent", encoding="utf-8")
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join, 2)
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        patches = [
            patch.object(server, "STORE", self.store),
            patch.object(server, "SOFTWARE_LIBRARY", self.library),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def request(self, method: str, path: str, payload=None):
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.httpd.server_port, timeout=5
        )
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if body else {}
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        result = (
            response.status,
            json.loads(response.read().decode("utf-8")),
        )
        connection.close()
        return result

    def test_resolve_text_reference_and_reject_outside_project(self) -> None:
        result = resolve_reference("@notes.txt", self.project.root)
        self.assertEqual(result["path"], "notes.txt")
        self.assertEqual(result["text"], "hello agent")
        self.assertTrue(result["previewable"])
        self.assertEqual(result["category"], "docs")
        self.assertEqual(len(result["sha256"]), 64)
        self.assertEqual(result["preview_chars"], len("hello agent"))
        self.assertFalse(result["truncated"])
        with self.assertRaises(ContextReferenceError) as outside:
            resolve_reference("@../secrets.txt", self.project.root)
        self.assertEqual(outside.exception.code, "reference_outside_project")

    def test_categories_and_preview_fingerprint(self) -> None:
        fixtures = {
            "inputs/indta.i": "* input\n",
            "scripts/case.py": "print('case')\n",
            "results/run.xlsx": "",
            "configs/project.yaml": "mode: simulate\n",
            "logs/run.log": "started\n",
            "reports/report.html": "<html></html>\n",
            "docs/design.md": "# design\n",
        }
        for relative, content in fixtures.items():
            path = self.project.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

        self.assertEqual(
            [item["id"] for item in context_categories()],
            [
                "inputs", "scripts", "results", "configs",
                "logs", "reports", "docs", "other",
            ],
        )
        for relative, expected in (
            ("inputs/indta.i", "inputs"),
            ("scripts/case.py", "scripts"),
            ("results/run.xlsx", "results"),
            ("configs/project.yaml", "configs"),
            ("logs/run.log", "logs"),
            ("reports/report.html", "reports"),
            ("docs/design.md", "docs"),
        ):
            self.assertEqual(classify_reference(relative), expected)

        searchable = search_references(
            self.project.root,
            category="inputs",
        )
        self.assertEqual([item["path"] for item in searchable], ["inputs/indta.i"])
        self.assertEqual(searchable[0]["category_label"], "输入卡")

        large_path = self.project.root / "docs" / "large.txt"
        large_path.write_text("x" * (MAX_PREVIEW_CHARS + 20), encoding="utf-8")
        large = resolve_reference("@docs/large.txt", self.project.root)
        self.assertTrue(large["truncated"])
        self.assertEqual(large["preview_chars"], MAX_PREVIEW_CHARS)
        self.assertEqual(large["source_chars"], MAX_PREVIEW_CHARS + 20)
        self.assertEqual(len(large["sha256"]), 64)

    def test_parse_multiple_references(self) -> None:
        (self.project.root / "config.yaml").write_text("mode: simulate\n", encoding="utf-8")
        values = parse_references(
            "请分析 @notes.txt 和 @config.yaml", self.project.root
        )
        self.assertEqual([item["path"] for item in values], ["notes.txt", "config.yaml"])

    def test_resolve_docx_and_xlsx_references(self) -> None:
        from openpyxl import Workbook

        document_xml = """<?xml version="1.0" encoding="UTF-8"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body>
    <w:p><w:r><w:t>设计说明第一段</w:t></w:r></w:p>
    <w:p><w:r><w:t>设计说明第二段</w:t></w:r></w:p>
  </w:body>
</w:document>
"""
        with zipfile.ZipFile(self.project.root / "design.docx", "w") as archive:
            archive.writestr("word/document.xml", document_xml)

        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "参数"
        sheet.append(["变量", "数值"])
        sheet.append(["L40:2@40", 304010001])
        workbook.save(self.project.root / "cases.xlsx")

        docx = resolve_reference("@design.docx", self.project.root)
        xlsx = resolve_reference("@cases.xlsx", self.project.root)
        self.assertIn("设计说明第一段", docx["text"])
        self.assertTrue(docx["previewable"])
        self.assertIn("[工作表: 参数]", xlsx["text"])
        self.assertIn("304010001", xlsx["text"])
        self.assertTrue(xlsx["previewable"])

    def test_api_search_and_resolve(self) -> None:
        scripts = self.project.root / "scripts"
        scripts.mkdir()
        (scripts / "notes-case.py").write_text("print('case')\n", encoding="utf-8")

        status, payload = self.request(
            "GET",
            "/api/ai/context/search?q=notes&category=docs",
        )
        self.assertEqual(status, 200)
        self.assertIn("notes.txt", [item["path"] for item in payload["references"]])
        self.assertNotIn(
            "scripts/notes-case.py",
            [item["path"] for item in payload["references"]],
        )

        status, payload = self.request(
            "GET",
            "/api/ai/context/search?q=notes&category=scripts",
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            [item["path"] for item in payload["references"]],
            ["scripts/notes-case.py"],
        )

        status, payload = self.request(
            "GET",
            "/api/ai/context/categories",
        )
        self.assertEqual(status, 200)
        self.assertIn(
            "inputs",
            [item["id"] for item in payload["categories"]],
        )

        status, payload = self.request(
            "POST",
            "/api/ai/context/resolve",
            {"text": "参考 @notes.txt"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["references"][0]["path"], "notes.txt")


if __name__ == "__main__":
    unittest.main()
