import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import kb
import storage


class StorageAndMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.data_file = self.root / "data.json"
        self.patches = [
            mock.patch.object(kb, "_data_file", return_value=self.data_file),
            mock.patch.object(kb, "_user_root", return_value=self.root),
        ]
        for patcher in self.patches:
            patcher.start()

    def tearDown(self):
        for patcher in reversed(self.patches):
            patcher.stop()
        self.temp.cleanup()

    def test_legacy_data_is_migrated_and_persisted(self):
        self.data_file.write_text(
            json.dumps({"cards": [], "meta": {"created": "2025-01-01"}}),
            encoding="utf-8",
        )

        data = kb.load_data()

        self.assertEqual(data["meta"]["schema_version"], kb.SCHEMA_VERSION)
        self.assertIn("actions", data)
        self.assertIn("conversation_memory", data)
        self.assertEqual(len(data["conversation_memory"]["scene_preferences"]), 6)
        persisted = json.loads(self.data_file.read_text(encoding="utf-8"))
        self.assertEqual(persisted["meta"]["schema_version"], kb.SCHEMA_VERSION)

    def test_future_schema_is_rejected_without_rewriting_file(self):
        original = {
            "meta": {"schema_version": kb.SCHEMA_VERSION + 1},
            "cards": [{"id": "future-data"}],
        }
        self.data_file.write_text(json.dumps(original), encoding="utf-8")

        with self.assertRaises(ValueError):
            kb.load_data()

        self.assertEqual(
            json.loads(self.data_file.read_text(encoding="utf-8")),
            original,
        )

    def test_failed_atomic_replace_preserves_original_file(self):
        target = self.root / "important.json"
        target.write_text('{"state":"before"}', encoding="utf-8")

        with mock.patch.object(storage.os, "replace", side_effect=OSError("simulated interruption")):
            with self.assertRaises(OSError):
                storage.atomic_write_text(target, '{"state":"after"}')

        self.assertEqual(target.read_text(encoding="utf-8"), '{"state":"before"}')
        self.assertEqual(list(self.root.glob(".important.json.*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
