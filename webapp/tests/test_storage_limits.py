import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import chatlog
import memories
import storage_policy


class StoragePolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.users = Path(self.temp.name) / "users"
        self.users.mkdir()
        self.users_patch = mock.patch.object(storage_policy, "USERS_DIR", self.users)
        self.users_patch.start()

    def tearDown(self):
        self.users_patch.stop()
        self.temp.cleanup()

    def test_account_quota_counts_files_and_rejects_overflow(self):
        user_root = self.users / "7"
        user_root.mkdir()
        (user_root / "data.bin").write_bytes(b"12345678")

        with mock.patch.object(storage_policy, "USER_STORAGE_LIMIT_BYTES", 10):
            status = storage_policy.user_storage_status(7)
            self.assertEqual(status["used_bytes"], 8)
            with self.assertRaises(storage_policy.StorageLimitError):
                storage_policy.ensure_user_write_allowed(7, 3)

    def test_disk_guard_uses_larger_absolute_or_percentage_reserve(self):
        usage = mock.Mock(total=10_000, used=8_500, free=1_500)
        with (
            mock.patch.object(storage_policy.shutil, "disk_usage", return_value=usage),
            mock.patch.object(storage_policy, "MIN_FREE_DISK_BYTES", 500),
            mock.patch.object(storage_policy, "MIN_FREE_DISK_PERCENT", 20),
        ):
            status = storage_policy.disk_status()
            self.assertEqual(status["reserve_bytes"], 2_000)
            with self.assertRaises(storage_policy.StorageLimitError):
                storage_policy.ensure_server_write_allowed(1)

    def test_aggregate_summary_contains_no_user_identity_or_content(self):
        for user_id, content in ((1, b"private"), (22, b"secret text")):
            root = self.users / str(user_id)
            root.mkdir()
            (root / "data.bin").write_bytes(content)

        summary = storage_policy.aggregate_storage_summary()
        serialized = json.dumps(summary, ensure_ascii=False)

        self.assertEqual(summary["user_count"], 2)
        self.assertEqual(summary["users_total_bytes"], 18)
        self.assertNotIn("private", serialized)
        self.assertNotIn("secret text", serialized)
        self.assertNotIn('"user_id"', serialized)


class ContentLimitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.users = Path(self.temp.name) / "users"
        self.patches = [
            mock.patch.object(memories, "USERS_DIR", self.users),
            mock.patch.object(chatlog, "USERS_DIR", self.users),
            mock.patch.object(memories.auth, "current_user_id", return_value=3),
            mock.patch.object(chatlog.auth, "current_user_id", return_value=3),
        ]
        for patcher in self.patches:
            patcher.start()

    def tearDown(self):
        for patcher in reversed(self.patches):
            patcher.stop()
        self.temp.cleanup()

    def test_memory_rejects_unsupported_oversized_and_too_many_photos(self):
        unsupported = "data:text/plain;base64," + base64.b64encode(b"x").decode()
        oversized = "data:image/jpeg;base64," + base64.b64encode(b"1234").decode()

        with self.assertRaisesRegex(ValueError, "只支持"):
            memories.add_entry({"photos": [unsupported]})
        with mock.patch.object(memories, "MAX_PHOTO_BYTES", 3):
            with self.assertRaisesRegex(ValueError, "单张照片"):
                memories.add_entry({"photos": [oversized]})
        with self.assertRaisesRegex(ValueError, "最多上传"):
            memories.add_entry({"photos": ["ignored"] * 10})

    def test_memory_can_switch_server_photo_to_verified_local_key(self):
        photo = "data:image/jpeg;base64," + base64.b64encode(b"photo").decode()
        entry = memories.add_entry({"title": "测试照片", "photos": [photo]})
        server_path = memories.photo_dir() / entry["photos"][0]
        self.assertTrue(server_path.exists())

        key = "memory:3:12345678-1234-1234-1234-123456789abc"
        result = memories.localize_entry_photos(entry["id"], [key])
        stored = memories.get_all()["entries"][0]

        self.assertEqual(result["localized"], 1)
        self.assertFalse(server_path.exists())
        self.assertEqual(stored["local_photo_keys"], [key])
        self.assertEqual(stored["photo_urls"], [])

    def test_chat_import_and_session_total_have_independent_limits(self):
        with mock.patch.object(chatlog, "MAX_IMPORT_BYTES", 5):
            with self.assertRaisesRegex(ValueError, "单次导入"):
                chatlog.import_session("过大", "你好")

        with (
            mock.patch.object(chatlog, "MAX_IMPORT_BYTES", 100),
            mock.patch.object(chatlog, "MAX_SESSION_BYTES", 10),
        ):
            session = chatlog.import_session("测试", "12345")
            with self.assertRaisesRegex(ValueError, "累计不能超过"):
                chatlog.append_to_session(session["id"], "67890")
            raw = chatlog._raw_file(session["id"]).read_text(encoding="utf-8")
            self.assertEqual(raw, "12345")

    def test_new_chat_can_keep_raw_text_only_in_browser(self):
        key = "chat:3:12345678-1234-1234-1234-123456789abc"
        session = chatlog.import_session(
            "本机对话",
            "第一行\n第二行",
            storage_mode="local",
            local_storage_key=key,
        )

        self.assertFalse(chatlog._raw_file(session["id"]).exists())
        listed = chatlog.list_sessions()["sessions"][0]
        self.assertEqual(listed["storage_mode"], "local")
        self.assertEqual(listed["local_storage_key"], key)
        self.assertTrue(chatlog.chunks_for_analysis_text("第一行\n第二行"))

    def test_existing_server_chat_is_deleted_only_after_localize_confirmation(self):
        session = chatlog.import_session("旧对话", "server copy")
        raw_path = chatlog._raw_file(session["id"])
        self.assertTrue(raw_path.exists())
        key = "chat:3:12345678-1234-1234-1234-123456789abc"

        result = chatlog.localize_session(session["id"], key)

        self.assertTrue(result["localized"])
        self.assertFalse(raw_path.exists())
        self.assertEqual(chatlog.get_session(session["id"])["local_storage_key"], key)


if __name__ == "__main__":
    unittest.main()
