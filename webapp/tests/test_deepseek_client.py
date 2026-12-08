import io
import json
import unittest
from unittest import mock

from ds_client import DeepSeekClient


class DeepSeekClientThinkingTests(unittest.TestCase):
    def setUp(self):
        self.client = DeepSeekClient("test-key", "deepseek-v4-flash")

    def test_complex_flash_request_explicitly_uses_max_thinking(self):
        response = io.BytesIO(json.dumps({
            "choices": [{"message": {"content": "完成"}}],
        }, ensure_ascii=False).encode("utf-8"))
        with mock.patch.object(self.client, "_request", return_value=response) as request:
            result = self.client.complete([{"role": "user", "content": "请深入分析这个方案的风险和利弊"}])

        payload = request.call_args.args[0]
        self.assertEqual(result, "完成")
        self.assertEqual(payload["thinking"], {"type": "enabled"})
        self.assertEqual(payload["reasoning_effort"], "max")
        self.assertFalse(payload["stream"])

    def test_simple_flash_request_keeps_thinking_enabled_at_high(self):
        response = io.BytesIO(
            b'data: {"choices":[{"delta":{"content":"OK"}}]}\n\n'
            b'data: [DONE]\n\n'
        )
        with mock.patch.object(self.client, "_request", return_value=response) as request:
            result = "".join(self.client.stream_chat([{"role": "user", "content": "今天有点累"}]))

        payload = request.call_args.args[0]
        self.assertEqual(result, "OK")
        self.assertEqual(payload["thinking"], {"type": "enabled"})
        self.assertEqual(payload["reasoning_effort"], "high")
        self.assertTrue(payload["stream"])

    def test_long_or_document_request_uses_max(self):
        long_payload = self.client._chat_payload(
            [{"role": "user", "content": "请帮我看看。" + "资料" * 50}],
            0.7,
            False,
        )
        document_payload = self.client._chat_payload(
            [{"role": "user", "content": "【附加文档：计划.md】\n内容"}],
            0.7,
            False,
        )

        self.assertEqual(long_payload["reasoning_effort"], "max")
        self.assertEqual(document_payload["reasoning_effort"], "max")

    def test_uncertain_empty_request_defaults_to_max(self):
        payload = self.client._chat_payload([], 0.7, False)

        self.assertEqual(payload["thinking"], {"type": "enabled"})
        self.assertEqual(payload["reasoning_effort"], "max")

    def test_non_v4_model_does_not_receive_unsupported_thinking_fields(self):
        payload = DeepSeekClient("test-key", "custom-model")._chat_payload([], 0.7, False)

        self.assertNotIn("thinking", payload)
        self.assertNotIn("reasoning_effort", payload)


if __name__ == "__main__":
    unittest.main()
