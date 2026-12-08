from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai.skills import (
    SkillError,
    SkillStore,
    export_skill,
    import_skill,
    list_skills,
    normalize_manifest,
    require_skill,
    seed_default_skills,
)


def manifest(skill_id: str = "custom-workflow") -> dict:
    return {
        "schema_version": 1,
        "id": skill_id,
        "name": "自定义全流程",
        "version": "1.0.0",
        "description": "用户自定义 Skill",
        "software_keys": ["nusolsyslmr"],
        "capabilities": ["plan", "apply", "run", "status", "diagnose", "rollback", "audit"],
        "enabled": True,
    }


class FakeProject:
    software_key = "nusolsyslmr"


class SkillStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="prisma-skills-")
        self.addCleanup(self.temp_dir.cleanup)
        self.directory = Path(self.temp_dir.name) / "skills"
        seed_default_skills(self.directory)
        self.patches = [
            patch("ai.skills.SKILLS_DIR", self.directory),
        ]
        for active in self.patches:
            active.start()
        self.addCleanup(self.stop_patches)

    def stop_patches(self) -> None:
        for active in reversed(self.patches):
            active.stop()

    def test_default_skills_are_seeded_and_management_hides_paths(self) -> None:
        payload = list_skills(FakeProject())
        ids = [item["id"] for item in payload["skills"]]
        self.assertEqual(
            ids,
            ["nusolsys-lmr-workflow", "relap5-test-workflow"],
        )
        self.assertEqual(payload["folder"], "skills")
        self.assertNotIn(str(self.directory), json.dumps(payload, ensure_ascii=False))
        nusolsys = payload["skills"][0]
        self.assertTrue(nusolsys["built_in"])
        self.assertEqual(nusolsys["default_for"], "nusolsyslmr")
        self.assertEqual(
            set(nusolsys["manifest"]),
            {
                "schema_version", "id", "name", "version", "description",
                "software_keys", "capabilities", "enabled",
            },
        )

    def test_save_edit_import_export_and_delete(self) -> None:
        created = import_skill(manifest())
        self.assertEqual(created["skill"]["id"], "custom-workflow")
        self.assertTrue((self.directory / "custom-workflow.json").is_file())

        updated = manifest()
        updated["name"] = "更新后的 Skill"
        saved = import_skill(updated)
        self.assertEqual(saved["skill"]["name"], "更新后的 Skill")
        self.assertEqual(len(list_skills()["skills"]), 3)

        exported = export_skill("custom-workflow")
        self.assertEqual(exported["manifest"], normalize_manifest(updated))
        self.assertEqual(exported["sha256"], saved["skill"]["sha256"])

        store = SkillStore(self.directory)
        renamed = dict(updated)
        renamed["id"] = "renamed-workflow"
        store.save(renamed, original_id="custom-workflow")
        self.assertFalse((self.directory / "custom-workflow.json").exists())
        self.assertTrue((self.directory / "renamed-workflow.json").exists())

        store.delete("renamed-workflow")
        self.assertEqual(len(list_skills()["skills"]), 2)

    def test_disabled_skill_is_not_available(self) -> None:
        disabled = manifest("disabled-workflow")
        disabled["enabled"] = False
        import_skill(disabled)

        from ai.skills import available_skills
        self.assertNotIn(
            "disabled-workflow",
            [skill.id for skill in available_skills(FakeProject())],
        )
        with self.assertRaises(SkillError) as raised:
            require_skill(FakeProject(), "disabled-workflow")
        self.assertEqual(raised.exception.code, "skill_disabled")

    def test_unknown_fields_cannot_turn_skill_into_code(self) -> None:
        unsafe = manifest()
        unsafe["script"] = "calc.exe"
        with self.assertRaises(SkillError) as raised:
            import_skill(unsafe)
        self.assertIn("不支持的字段", str(raised.exception))

        bad_stage = manifest()
        bad_stage["capabilities"] = ["plan", "execute_arbitrary_code"]
        with self.assertRaises(SkillError):
            import_skill(bad_stage)

        bad_path = manifest()
        bad_path["software_keys"] = ["../outside"]
        with self.assertRaises(SkillError):
            import_skill(bad_path)

    def test_invalid_file_is_reported_but_does_not_break_workflow(self) -> None:
        (self.directory / "broken.json").write_text(
            '{"id":"broken"}', encoding="utf-8"
        )
        payload = list_skills()
        broken = next(item for item in payload["skills"] if item["id"] == "broken")
        self.assertFalse(broken["valid"])
        self.assertTrue(broken["error"])
        self.assertEqual(
            require_skill(FakeProject(), "nusolsys-lmr-workflow").id,
            "nusolsys-lmr-workflow",
        )


if __name__ == "__main__":
    unittest.main()
