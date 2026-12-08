import base64
import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import app
import auth


class AccessPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        safe_disk = mock.Mock(
            total=100 * 1024**3,
            used=50 * 1024**3,
            free=50 * 1024**3,
        )
        self.patches = [
            mock.patch.object(auth, "KNOWLEDGE", self.root),
            mock.patch.object(auth, "DB_FILE", self.root / "users.db"),
            mock.patch.object(auth, "OWNER_EMAIL", "owner@example.com"),
            mock.patch.object(app.account_data, "USERS_DIR", self.root / "users"),
            mock.patch.object(app.storage_policy, "USERS_DIR", self.root / "users"),
            mock.patch.object(app.memories, "USERS_DIR", self.root / "users"),
            mock.patch.object(app.chatlog, "USERS_DIR", self.root / "users"),
            mock.patch.object(app.kb, "USERS_DIR", self.root / "users"),
            mock.patch.object(
                app.storage_policy.shutil,
                "disk_usage",
                return_value=safe_disk,
            ),
            mock.patch.object(app.kb, "ensure_user_data", return_value=None),
        ]
        for patcher in self.patches:
            patcher.start()
        auth.init_db()
        auth._rate_hits.clear()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        auth.clear_current_user()
        auth._rate_hits.clear()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.temp.cleanup()

    def request(self, path, method="GET", body=None, cookie="", extra_headers=None):
        data = None
        headers = dict(extra_headers or {})
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if cookie:
            headers["Cookie"] = cookie
        request = urllib.request.Request(
            self.base_url + path,
            data=data,
            headers=headers,
            method=method,
        )
        try:
            response = urllib.request.urlopen(request, timeout=3)
            return response.status, response.read(), response.headers
        except urllib.error.HTTPError as error:
            return error.code, error.read(), error.headers

    def test_registration_is_open_without_invite_or_activation_code(self):
        status, body, headers = self.request(
            "/api/register",
            method="POST",
            body={"email": "new-user@example.com", "password": "secret123"},
        )

        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["ok"])
        self.assertIn("session=", headers.get("Set-Cookie", ""))

    def test_https_proxy_adds_secure_cookie_attribute(self):
        status, _, headers = self.request(
            "/api/register",
            method="POST",
            body={"email": "secure@example.com", "password": "secret123"},
            extra_headers={"X-Forwarded-Proto": "https"},
        )

        self.assertEqual(status, 200)
        self.assertIn("Secure", headers.get("Set-Cookie", ""))

    def test_account_endpoint_exposes_stable_id_for_browser_storage_isolation(self):
        token = auth.register("storage@example.com", "secret123")
        status, body, _ = self.request("/api/me", cookie=f"session={token}")

        self.assertEqual(status, 200)
        account = json.loads(body)
        self.assertIsInstance(account["id"], int)
        self.assertEqual(account["email"], "storage@example.com")
        self.assertIn("used_bytes", account["storage"])
        self.assertGreater(account["storage"]["limit_bytes"], 0)
        self.assertIn("photos", account["local_data"])
        self.assertIn("chatlogs", account["local_data"])

    def test_oversized_request_is_rejected_before_registration(self):
        with mock.patch.object(app.storage_policy, "MAX_REQUEST_BYTES", 64):
            status, body, _ = self.request(
                "/api/register",
                method="POST",
                body={"email": "large@example.com", "password": "x" * 100},
            )

        self.assertEqual(status, 413)
        self.assertIn("单次请求不能超过", json.loads(body)["error"])

    def test_user_write_is_rejected_when_account_quota_is_full(self):
        token = auth.register("full@example.com", "secret123")
        user = auth.user_for_token(token)
        user_root = self.root / "users" / str(user["id"])
        user_root.mkdir(parents=True)
        (user_root / "full.bin").write_bytes(b"x" * 10)

        with mock.patch.object(app.storage_policy, "USER_STORAGE_LIMIT_BYTES", 10):
            status, body, _ = self.request(
                "/api/action",
                method="POST",
                body={"operation": "create", "title": "不会写入"},
                cookie=f"session={token}",
            )

        self.assertEqual(status, 507)
        self.assertIn("账号存储", json.loads(body)["error"])

    def test_owner_cannot_access_removed_user_content_admin(self):
        token = auth.register("owner@example.com", "secret123")
        cookie = f"session={token}"

        for path in ("/admin", "/api/admin/users", "/api/admin/user?id=1"):
            with self.subTest(path=path):
                status, _, _ = self.request(path, cookie=cookie)
                self.assertEqual(status, 404)

    def test_owner_can_adjust_account_limits_without_accessing_user_content(self):
        owner_token = auth.register("owner@example.com", "secret123")
        member_token = auth.register("member@example.com", "secret123")
        member = auth.user_for_token(member_token)
        auth.try_consume_daily(member["id"])

        member_status, _, _ = self.request(
            "/api/admin/account-limits",
            cookie=f"session={member_token}",
        )
        owner_status, body, _ = self.request(
            "/api/admin/account-limits",
            cookie=f"session={owner_token}",
        )
        self.assertEqual(member_status, 403)
        self.assertEqual(owner_status, 200)
        payload = json.loads(body)
        account = next(item for item in payload["accounts"] if item["id"] == member["id"])
        self.assertEqual(account["email"], "member@example.com")
        self.assertEqual(account["used"], 1)
        self.assertNotIn("pwd_hash", json.dumps(payload))

        update_status, update_body, _ = self.request(
            "/api/admin/account-limit",
            method="POST",
            body={"user_id": member["id"], "daily_limit": 1},
            cookie=f"session={owner_token}",
        )
        self.assertEqual(update_status, 200)
        self.assertEqual(json.loads(update_body)["limit"], 1)
        self.assertFalse(auth.try_consume_daily(member["id"])["ok"])

        reset_status, reset_body, _ = self.request(
            "/api/admin/account-limit",
            method="POST",
            body={"user_id": member["id"], "daily_limit": None},
            cookie=f"session={owner_token}",
        )
        self.assertEqual(reset_status, 200)
        self.assertEqual(json.loads(reset_body)["limit"], auth.DAILY_LIMIT)

    def test_document_extract_requires_login_and_does_not_write_user_storage(self):
        encoded = base64.b64encode("文档内容".encode("utf-8")).decode("ascii")
        anonymous_status, _, _ = self.request(
            "/api/document/extract",
            method="POST",
            body={"name": "note.txt", "content_base64": encoded},
        )
        token = auth.register("document@example.com", "secret123")
        user = auth.user_for_token(token)
        status, body, _ = self.request(
            "/api/document/extract",
            method="POST",
            body={"name": "note.txt", "content_base64": encoded},
            cookie=f"session={token}",
        )

        self.assertEqual(anonymous_status, 401)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["text"], "文档内容")
        user_root = self.root / "users" / str(user["id"])
        self.assertEqual(list(user_root.rglob("*")), [])

    def test_conversation_memory_is_private_editable_and_can_generate_alternative(self):
        first_token = auth.register("memory-one@example.com", "secret123")
        second_token = auth.register("memory-two@example.com", "secret123")

        add_status, add_body, _ = self.request(
            "/api/conversation-memory",
            method="POST",
            body={
                "operation": "add_fact",
                "kind": "goal",
                "scene": "technical",
                "text": "正在推进知识库产品上线",
            },
            cookie=f"session={first_token}",
        )
        self.assertEqual(add_status, 200)
        self.assertTrue(json.loads(add_body)["ok"])

        first_status, first_body, _ = self.request(
            "/api/conversation-memory", cookie=f"session={first_token}",
        )
        second_status, second_body, _ = self.request(
            "/api/conversation-memory", cookie=f"session={second_token}",
        )
        self.assertEqual(first_status, 200)
        self.assertEqual(second_status, 200)
        self.assertEqual(len(json.loads(first_body)["facts"]), 1)
        self.assertEqual(json.loads(second_body)["facts"], [])

        client = mock.Mock()
        client.complete.return_value = "这次先只回应你提到的具体问题。"
        with mock.patch.object(app, "make_client", return_value=client):
            alternative_status, alternative_body, _ = self.request(
                "/api/response-feedback/alternative",
                method="POST",
                body={
                    "messages": [
                        {"role": "user", "content": "今天很累"},
                        {"role": "assistant", "content": "这里有五个建议。"},
                    ],
                    "user_text": "今天很累",
                    "reasons": ["action_too_soon"],
                },
                cookie=f"session={first_token}",
                extra_headers={app.PERSONAL_API_KEY_HEADER: "example-personal-key"},
            )

        self.assertEqual(alternative_status, 200)
        alternative = json.loads(alternative_body)
        self.assertEqual(alternative["reply"], "这次先只回应你提到的具体问题。")
        self.assertEqual(alternative["scene"]["id"], "emotional")
        sent_messages = client.complete.call_args.args[0]
        self.assertIn("过早给建议", sent_messages[-1]["content"])

    def test_personal_key_is_request_scoped_and_still_consumes_owner_quota(self):
        token = auth.register("byok@example.com", "secret123")
        user = auth.user_for_token(token)
        auth.set_account_daily_limit(user["id"], 1)
        client = mock.Mock()
        client.stream_chat.return_value = ["使用个人 Key 的回答"]
        personal_key = "sk-personal-1234567890"

        with mock.patch.object(app, "make_client", return_value=client) as make_client:
            first_status, _, _ = self.request(
                "/api/chat",
                method="POST",
                body={"messages": [{"role": "user", "content": "测试个人 Key"}]},
                cookie=f"session={token}",
                extra_headers={app.PERSONAL_API_KEY_HEADER: personal_key},
            )
            second_status, second_body, _ = self.request(
                "/api/chat",
                method="POST",
                body={"messages": [{"role": "user", "content": "不能绕过额度"}]},
                cookie=f"session={token}",
                extra_headers={app.PERSONAL_API_KEY_HEADER: personal_key},
            )

        self.assertEqual(first_status, 200)
        self.assertEqual(second_status, 429)
        self.assertIn("今日额度已用完", json.loads(second_body)["error"])
        make_client.assert_called_once_with(personal_key)
        self.assertEqual(auth.get_usage(user["id"])["used"], 1)

    def test_ai_request_without_personal_key_is_rejected_before_quota(self):
        token = auth.register("key-required@example.com", "secret123")
        user = auth.user_for_token(token)

        with mock.patch.object(app, "make_client") as make_client:
            status, body, _ = self.request(
                "/api/chat",
                method="POST",
                body={"messages": [{"role": "user", "content": "不应使用站点 Key"}]},
                cookie=f"session={token}",
            )

        self.assertEqual(status, 400)
        self.assertIn("个人 DeepSeek API Key", json.loads(body)["error"])
        self.assertEqual(auth.get_usage(user["id"])["used"], 0)
        make_client.assert_not_called()

    def test_user_can_select_only_flash_or_pro_without_bypassing_quota(self):
        token = auth.register("model-choice@example.com", "secret123")
        user = auth.user_for_token(token)
        personal_key = "sk-model-choice-1234567890"
        client = mock.Mock()
        client.stream_chat.return_value = ["Pro 回答"]

        with mock.patch.object(app, "make_client", return_value=client) as make_client:
            status, _, _ = self.request(
                "/api/chat",
                method="POST",
                body={"messages": [{"role": "user", "content": "深入分析这个问题"}]},
                cookie=f"session={token}",
                extra_headers={
                    app.PERSONAL_API_KEY_HEADER: personal_key,
                    app.PERSONAL_MODEL_HEADER: "deepseek-v4-pro",
                },
            )

        self.assertEqual(status, 200)
        make_client.assert_called_once_with(personal_key, "deepseek-v4-pro")
        self.assertEqual(auth.get_usage(user["id"])["used"], 1)

        invalid_token = auth.register("model-invalid@example.com", "secret123")
        invalid_user = auth.user_for_token(invalid_token)
        invalid_status, invalid_body, _ = self.request(
            "/api/chat",
            method="POST",
            body={"messages": [{"role": "user", "content": "测试任意模型"}]},
            cookie=f"session={invalid_token}",
            extra_headers={
                app.PERSONAL_API_KEY_HEADER: personal_key,
                app.PERSONAL_MODEL_HEADER: "any-unapproved-model",
            },
        )
        self.assertEqual(invalid_status, 400)
        self.assertIn("Flash 或 Pro", json.loads(invalid_body)["error"])
        self.assertEqual(auth.get_usage(invalid_user["id"])["used"], 0)

    def test_personal_key_connection_test_is_fixed_and_does_not_consume_daily_quota(self):
        token = auth.register("key-test@example.com", "secret123")
        user = auth.user_for_token(token)
        client = mock.Mock(model="deepseek-v4-flash")
        client.complete.return_value = "连接成功"
        personal_key = "sk-personal-test-123456"

        with mock.patch.object(app, "make_client", return_value=client) as make_client:
            status, body, _ = self.request(
                "/api/personal-key/test",
                method="POST",
                cookie=f"session={token}",
                extra_headers={app.PERSONAL_API_KEY_HEADER: personal_key},
            )

        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["ok"])
        self.assertEqual(auth.get_usage(user["id"])["used"], 0)
        make_client.assert_called_once_with(personal_key)
        sent_messages = client.complete.call_args.args[0]
        self.assertEqual(len(sent_messages), 1)
        self.assertIn("连接测试", sent_messages[0]["content"])

    def test_personal_key_envelope_sync_is_password_guarded_and_account_isolated(self):
        first_token = auth.register("key-sync-one@example.com", "secret123")
        second_token = auth.register("key-sync-two@example.com", "secret123")
        first_user = auth.user_for_token(first_token)
        envelope = {
            "version": 1,
            "kdf": "PBKDF2-SHA256",
            "iterations": 310000,
            "cipher": "AES-256-GCM",
            "salt": base64.b64encode(b"s" * 16).decode("ascii"),
            "iv": base64.b64encode(b"i" * 12).decode("ascii"),
            "ciphertext": base64.b64encode(b"encrypted-key-payload" + b"t" * 16).decode("ascii"),
        }

        bad_status, bad_body, _ = self.request(
            "/api/personal-key/sync",
            method="POST",
            body={"operation": "save", "password": "wrong-password", "envelope": envelope},
            cookie=f"session={first_token}",
        )
        self.assertEqual(bad_status, 400)
        self.assertIn("密码不正确", json.loads(bad_body)["error"])

        save_status, save_body, _ = self.request(
            "/api/personal-key/sync",
            method="POST",
            body={"operation": "save", "password": "secret123", "envelope": envelope},
            cookie=f"session={first_token}",
        )
        self.assertEqual(save_status, 200)
        self.assertTrue(json.loads(save_body)["configured"])

        first_status, first_body, _ = self.request(
            "/api/personal-key/sync",
            cookie=f"session={first_token}",
        )
        second_status, second_body, _ = self.request(
            "/api/personal-key/sync",
            cookie=f"session={second_token}",
        )
        self.assertEqual(first_status, 200)
        self.assertEqual(second_status, 200)
        self.assertEqual(json.loads(first_body)["envelope"], envelope)
        self.assertFalse(json.loads(second_body)["configured"])

        with auth._conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM personal_key_envelopes WHERE user_id = ?",
                (first_user["id"],),
            ).fetchone()
        self.assertEqual(row["n"], 1)

        delete_status, delete_body, _ = self.request(
            "/api/personal-key/sync",
            method="POST",
            body={"operation": "delete", "password": "secret123"},
            cookie=f"session={first_token}",
        )
        self.assertEqual(delete_status, 200)
        self.assertFalse(json.loads(delete_body)["configured"])
        self.assertFalse(auth.get_personal_key_envelope(first_user["id"])["configured"])

    def test_personal_key_envelope_validation_and_account_deletion_cleanup(self):
        token = auth.register("key-cleanup@example.com", "secret123")
        user = auth.user_for_token(token)
        valid = {
            "version": 1,
            "kdf": "PBKDF2-SHA256",
            "iterations": 310000,
            "cipher": "AES-256-GCM",
            "salt": base64.b64encode(b"a" * 16).decode("ascii"),
            "iv": base64.b64encode(b"b" * 12).decode("ascii"),
            "ciphertext": base64.b64encode(b"c" * 32).decode("ascii"),
        }
        invalid = dict(valid, iterations=1000)
        invalid_status, invalid_body, _ = self.request(
            "/api/personal-key/sync",
            method="POST",
            body={"operation": "save", "password": "secret123", "envelope": invalid},
            cookie=f"session={token}",
        )
        self.assertEqual(invalid_status, 400)
        self.assertIn("强度参数", json.loads(invalid_body)["error"])

        auth.save_personal_key_envelope(user["id"], valid)
        status, _, _ = self.request(
            "/api/account/delete",
            method="POST",
            body={"password": "secret123", "confirmation": "永久删除"},
            cookie=f"session={token}",
        )
        self.assertEqual(status, 200)
        self.assertFalse(auth.get_personal_key_envelope(user["id"])["configured"])

    def test_invite_management_endpoints_are_removed(self):
        token = auth.register("owner@example.com", "secret123")
        cookie = f"session={token}"

        get_status, _, _ = self.request("/api/invites", cookie=cookie)
        post_status, _, _ = self.request(
            "/api/invite",
            method="POST",
            body={"note": "unused"},
            cookie=cookie,
        )

        self.assertEqual(get_status, 404)
        self.assertEqual(post_status, 404)

    def test_cross_site_post_is_rejected_without_logging_user_out(self):
        token = auth.register("owner@example.com", "secret123")
        status, _, _ = self.request(
            "/api/logout",
            method="POST",
            body={},
            cookie=f"session={token}",
            extra_headers={"Origin": "https://attacker.example"},
        )

        self.assertEqual(status, 403)
        self.assertIsNotNone(auth.user_for_token(token))

    def test_static_file_path_cannot_escape_static_directory(self):
        status, _, _ = self.request("/static/%2e%2e/.env")
        self.assertEqual(status, 404)

    def test_privacy_page_is_public_before_login(self):
        status, body, headers = self.request("/privacy")

        self.assertEqual(status, 200)
        text = body.decode("utf-8")
        self.assertIn("数据与隐私说明", text)
        self.assertIn("不能承诺", text)
        self.assertIn("如何永久删除", text)
        self.assertEqual(headers.get("Cache-Control"), "no-store")

    def test_account_export_contains_server_data_but_not_credentials(self):
        token = auth.register("export@example.com", "secret123")
        user = auth.user_for_token(token)
        envelope = {
            "version": 1,
            "kdf": "PBKDF2-SHA256",
            "iterations": 310000,
            "cipher": "AES-256-GCM",
            "salt": base64.b64encode(b"s" * 16).decode("ascii"),
            "iv": base64.b64encode(b"i" * 12).decode("ascii"),
            "ciphertext": base64.b64encode(b"export-secret-ciphertext-marker" + b"t" * 16).decode("ascii"),
        }
        auth.save_personal_key_envelope(user["id"], envelope)
        user_root = self.root / "users" / str(user["id"])
        (user_root / "chatlogs" / "raw").mkdir(parents=True)
        (user_root / "data.json").write_text('{"cards":[{"title":"测试认知"}]}', encoding="utf-8")
        (user_root / "chatlogs" / "raw" / "sample.txt").write_text("原始对话", encoding="utf-8")

        status, body, headers = self.request(
            "/api/account/export",
            cookie=f"session={token}",
        )

        self.assertEqual(status, 200)
        self.assertEqual(headers.get_content_type(), "application/zip")
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            names = set(archive.namelist())
            self.assertIn("manifest.json", names)
            self.assertIn("原始数据/data.json", names)
            self.assertIn("原始数据/chatlogs/raw/sample.txt", names)
            exported = "\n".join(
                archive.read(name).decode("utf-8", errors="ignore")
                for name in names
            )
        self.assertNotIn("secret123", exported)
        self.assertNotIn("pwd_hash", exported)
        self.assertNotIn(envelope["ciphertext"], exported)

    def test_account_deletion_requires_password_and_removes_user_directory(self):
        token = auth.register("delete@example.com", "secret123")
        user = auth.user_for_token(token)
        user_root = self.root / "users" / str(user["id"])
        user_root.mkdir(parents=True)
        (user_root / "data.json").write_text('{"cards":[]}', encoding="utf-8")

        bad_status, bad_body, _ = self.request(
            "/api/account/delete",
            method="POST",
            body={"password": "wrong-password", "confirmation": "永久删除"},
            cookie=f"session={token}",
        )

        self.assertEqual(bad_status, 400)
        self.assertIn("密码不正确", json.loads(bad_body)["error"])
        self.assertTrue(user_root.exists())
        self.assertIsNotNone(auth.user_for_token(token))

        status, body, headers = self.request(
            "/api/account/delete",
            method="POST",
            body={"password": "secret123", "confirmation": "永久删除"},
            cookie=f"session={token}",
        )

        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["ok"])
        self.assertIn("Max-Age=0", headers.get("Set-Cookie", ""))
        self.assertFalse(user_root.exists())
        self.assertIsNone(auth.user_for_token(token))

    def test_product_metrics_are_aggregate_owner_only_and_deduplicated(self):
        self.request("/login")
        owner_token = auth.register("owner@example.com", "secret123")
        owner = auth.user_for_token(owner_token)
        user_token = auth.register("member@example.com", "secret123")
        member = auth.user_for_token(user_token)
        auth.record_product_event(
            "registration_completed", owner["id"], once_per_user=True
        )
        auth.record_product_event(
            "registration_completed", member["id"], once_per_user=True
        )
        first = auth.record_product_event(
            "first_chat_completed", member["id"], once_per_user=True
        )
        duplicate = auth.record_product_event(
            "first_chat_completed", member["id"], once_per_user=True
        )

        member_status, _, _ = self.request(
            "/api/product-metrics",
            cookie=f"session={user_token}",
        )
        owner_status, body, _ = self.request(
            "/api/product-metrics",
            cookie=f"session={owner_token}",
        )

        self.assertTrue(first)
        self.assertFalse(duplicate)
        self.assertEqual(member_status, 403)
        self.assertEqual(owner_status, 200)
        metrics = json.loads(body)
        funnel = {item["event"]: item for item in metrics["funnel"]}
        self.assertEqual(metrics["landing_views"], 1)
        self.assertEqual(funnel["registration_completed"]["count"], 2)
        self.assertEqual(funnel["first_chat_completed"]["count"], 1)
        serialized = json.dumps(metrics, ensure_ascii=False)
        self.assertNotIn("owner@example.com", serialized)
        self.assertNotIn("member@example.com", serialized)
        self.assertIn("不含正文", metrics["privacy"])
        self.assertIn("storage", metrics)
        self.assertIn("不读取或返回文件内容", metrics["storage"]["privacy"])


if __name__ == "__main__":
    unittest.main()
