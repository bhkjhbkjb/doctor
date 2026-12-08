import unittest

import conversation_memory


class ConversationMemoryTests(unittest.TestCase):
    def setUp(self):
        self.data = {"conversation_memory": conversation_memory.default_memory()}

    def test_scene_classifier_separates_emotional_technical_and_decision(self):
        self.assertEqual(conversation_memory.classify_scene("今天特别累，只想说两句")["id"], "emotional")
        self.assertEqual(conversation_memory.classify_scene("这个 Python API 为什么会超时")["id"], "technical")
        self.assertEqual(conversation_memory.classify_scene("两个方案我该如何权衡风险")["id"], "decision")

    def test_runtime_only_uses_relevant_facts_scene_rules_and_one_example(self):
        memory = self.data["conversation_memory"]
        memory["facts"] = [
            {
                "id": "fact-product", "kind": "goal", "text": "正在推进个人知识库产品上线",
                "scenes": ["technical"], "status": "active", "updated_at": "2026-08-01",
                "source": {"type": "manual", "label": "用户手动添加"},
            },
            {
                "id": "fact-family", "kind": "stable", "text": "周末会陪家人散步",
                "scenes": ["relationship"], "status": "active", "updated_at": "2026-08-01",
                "source": {"type": "manual", "label": "用户手动添加"},
            },
        ]
        memory["examples"] = [
            {
                "id": "example-1", "scene": "technical", "verdict": "approved",
                "user_text": "知识库接口怎么改", "assistant_text": "先看数据流，再决定接口。",
                "status": "active", "created_at": "2026-08-01",
            },
            {
                "id": "example-2", "scene": "emotional", "verdict": "approved",
                "user_text": "今天很累", "assistant_text": "先休息。",
                "status": "active", "created_at": "2026-08-02",
            },
        ]

        result = conversation_memory.runtime_context(self.data, "知识库产品的 API 应该怎么调整")

        self.assertEqual(result["scene"]["id"], "technical")
        self.assertEqual([item["id"] for item in result["facts"]], ["fact-product"])
        self.assertEqual(result["example"]["id"], "example-1")
        self.assertIn("技术讨论", result["prompt"])
        self.assertNotIn("周末会陪家人散步", result["prompt"])
        self.assertNotIn("先休息", result["prompt"])

    def test_positive_feedback_becomes_an_approved_example(self):
        result = conversation_memory.record_feedback(self.data, {
            "message_id": "assistant-1",
            "rating": "approved",
            "user_text": "今天很累",
            "assistant_text": "那就先别逼自己解释清楚。",
        })

        self.assertTrue(result["ok"])
        self.assertEqual(result["example"]["verdict"], "approved")
        runtime = conversation_memory.runtime_context(self.data, "今天还是很疲惫")
        self.assertEqual(runtime["example"]["message_id"], "assistant-1")

    def test_three_similar_negative_feedbacks_only_create_a_pending_rule(self):
        for index in range(3):
            result = conversation_memory.record_feedback(self.data, {
                "message_id": f"assistant-{index}",
                "rating": "rejected",
                "user_text": "今天很累",
                "assistant_text": "这里有五个步骤。",
                "reasons": ["action_too_soon"],
            })

        self.assertIsNotNone(result["candidate"])
        candidate = result["candidate"]
        self.assertEqual(candidate["status"], "pending")
        active_rules = [
            item for item in self.data["conversation_memory"]["scene_preferences"]
            if item.get("source", {}).get("type") == "feedback_pattern"
        ]
        self.assertEqual(active_rules, [])

        accepted = conversation_memory.apply_operation(self.data, {
            "operation": "accept_candidate",
            "id": candidate["id"],
            "rule": "情绪低落时，先理解处境，不主动列行动。",
        })
        self.assertTrue(accepted["ok"])
        rule = accepted["item"]
        self.assertEqual(rule["scene"], "emotional")
        self.assertEqual(rule["source"]["type"], "feedback_pattern")
        self.assertEqual(candidate["status"], "accepted")

    def test_pending_rule_is_withdrawn_if_user_changes_a_feedback(self):
        result = None
        for index in range(3):
            result = conversation_memory.record_feedback(self.data, {
                "message_id": f"assistant-{index}",
                "rating": "rejected",
                "user_text": "今天很累",
                "assistant_text": "这里有五个步骤。",
                "reasons": ["action_too_soon"],
            })
        candidate = result["candidate"]

        conversation_memory.record_feedback(self.data, {
            "message_id": "assistant-2",
            "rating": "approved",
            "user_text": "今天很累",
            "assistant_text": "现在回看，原回复也可以保留。",
        })

        self.assertEqual(candidate["status"], "withdrawn")

    def test_manual_memory_can_be_edited_archived_and_restored(self):
        added = conversation_memory.apply_operation(self.data, {
            "operation": "add_fact",
            "kind": "boundary",
            "scene": "relationship",
            "text": "不要替我猜测对方动机。",
        })["item"]
        self.assertEqual(added["source"]["type"], "manual")

        conversation_memory.apply_operation(self.data, {
            "operation": "edit_fact", "id": added["id"], "kind": "boundary",
            "scene": "relationship", "text": "没有证据时，不要替我猜测对方动机。",
        })
        conversation_memory.apply_operation(self.data, {
            "operation": "archive_fact", "id": added["id"],
        })
        self.assertEqual(added["status"], "archived")
        conversation_memory.apply_operation(self.data, {
            "operation": "restore_fact", "id": added["id"],
        })
        self.assertEqual(added["status"], "active")

        conversation_memory.apply_operation(self.data, {
            "operation": "archive_fact", "id": added["id"],
        })
        conversation_memory.apply_operation(self.data, {
            "operation": "delete_fact", "id": added["id"],
        })
        self.assertEqual(self.data["conversation_memory"]["facts"], [])

    def test_default_memory_is_not_shared_between_users(self):
        left = conversation_memory.default_memory()
        right = conversation_memory.default_memory()
        left["facts"].append({"id": "private"})

        self.assertEqual(right["facts"], [])


if __name__ == "__main__":
    unittest.main()
