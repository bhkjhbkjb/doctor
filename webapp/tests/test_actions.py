import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import kb
import prompts


class DistillActionParserTests(unittest.TestCase):
    def test_parses_action_block(self):
        result = prompts.parse_distill(
            """HAS_CONTENT: yes
SUMMARY: 把项目想法变成一次真实验证
@ACTION
TITLE: 发出项目初稿
TYPE: project
WHY: 尽快获得真实反馈
FIRST_STEP: 整理三张核心页面截图
DONE_WHEN: 初稿已发给一位目标用户并收到回复
@NOTE: 先让真实反馈进入系统。
"""
        )

        self.assertEqual(len(result["actions"]), 1)
        self.assertEqual(result["actions"][0]["title"], "发出项目初稿")
        self.assertEqual(result["actions"][0]["type"], "project")
        self.assertIn("目标用户", result["actions"][0]["done_when"])

    def test_distill_prompt_no_longer_requests_portrait_scores(self):
        self.assertNotIn("@PORTRAIT\n", prompts.DISTILL_SYSTEM)
        self.assertNotIn("认知肖像评分", prompts.DISTILL_SYSTEM)
        self.assertIn("不要输出分数、百分比、成熟度", prompts.DISTILL_SYSTEM)


class ActionDataTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.data_file = self.root / "data.json"
        data = copy.deepcopy(kb.DEFAULT_DATA)
        data["meta"]["created"] = kb.today()
        self.data_file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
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

    def test_create_and_complete_action_requires_evidence(self):
        created = kb.create_action({
            "title": "发出项目初稿",
            "type": "project",
            "first_step": "整理三张截图",
            "due_date": "2026-07-15",
        })
        self.assertTrue(created["ok"])
        action_id = created["action"]["id"]

        rejected = kb.update_action({"id": action_id, "operation": "complete", "evidence": ""})
        self.assertFalse(rejected["ok"])

        completed = kb.update_action({
            "id": action_id,
            "operation": "complete",
            "evidence": "初稿已发出，收到两条修改意见。",
            "learning": "用户更关心首次使用是否足够简单。",
        })
        self.assertTrue(completed["ok"])
        self.assertEqual(completed["action"]["status"], "done")
        self.assertEqual(len(completed["action"]["evidence"]), 1)
        self.assertEqual(
            completed["action"]["evidence"][0]["learning"],
            "用户更关心首次使用是否足够简单。",
        )
        self.assertTrue((self.root / "actions" / "next-actions.md").exists())
        self.assertIn(
            "新认识：用户更关心首次使用是否足够简单。",
            (self.root / "actions" / "next-actions.md").read_text(encoding="utf-8"),
        )

    def test_converting_gap_is_idempotent(self):
        data = kb.load_data()
        data["gaps"].append({
            "id": "gap-1",
            "text": "还没有验证目标用户是否愿意使用",
            "direction": "约一位目标用户看初稿",
            "status": "open",
            "source": kb.today(),
        })
        kb.save_data(data)

        first = kb.convert_gap_to_action("gap-1")
        second = kb.convert_gap_to_action("gap-1")

        self.assertTrue(first["ok"])
        self.assertFalse(first["existing"])
        self.assertTrue(second["existing"])
        self.assertEqual(len(kb.load_data()["actions"]), 1)

    def test_completing_gap_action_resolves_source_only_with_confirmation(self):
        data = kb.load_data()
        data["gaps"].append({
            "id": "gap-confirm",
            "text": "目标用户是否理解首页",
            "direction": "请一位用户口述他看到的内容",
            "status": "open",
            "source": kb.today(),
        })
        kb.save_data(data)
        action_id = kb.convert_gap_to_action("gap-confirm")["action"]["id"]

        completed = kb.update_action({
            "id": action_id,
            "operation": "complete",
            "evidence": "用户能说出首页的三个步骤。",
            "learning": "步骤清楚，但价值主张仍然偏抽象。",
        })
        self.assertFalse(completed["source_gap_resolved"])
        self.assertEqual(kb.load_data()["gaps"][0]["status"], "open")

        confirmed = kb.update_action({
            "id": action_id,
            "operation": "complete",
            "evidence": "第二位用户也能正确复述。",
            "resolve_source_gap": True,
        })
        self.assertTrue(confirmed["source_gap_resolved"])
        self.assertEqual(kb.load_data()["gaps"][0]["status"], "resolved")

    def test_converting_card_creates_traceable_action(self):
        data = kb.load_data()
        data["cards"].append({
            "id": "card-1", "title": "先做一次真实验证", "date": kb.today(),
            "topics": ["项目"], "core": "反馈比继续猜测更有价值。",
            "why": "避免闭门造车", "extend": "邀请一位用户试用",
        })
        kb.save_data(data)

        first = kb.convert_card_to_action("card-1")
        second = kb.convert_card_to_action("card-1")

        self.assertTrue(first["ok"])
        self.assertFalse(first["existing"])
        self.assertTrue(second["existing"])
        self.assertEqual(first["action"]["source_type"], "card")
        self.assertEqual(first["action"]["source_id"], "card-1")

    def test_distill_report_returns_created_ids_for_post_save_navigation(self):
        report = kb.apply_distill({
            "summary": "把一次想法变成可执行验证",
            "cards": [{"title": "先验证再扩展", "core": "真实反馈优先。"}],
            "actions": [{"title": "约一位用户看初稿", "first_step": "发出邀请"}],
            "gaps": [{"text": "用户是否愿意使用", "direction": "完成一次访谈"}],
        })

        self.assertEqual(len(report["created_ids"]["cards"]), 1)
        self.assertEqual(len(report["created_ids"]["actions"]), 1)
        self.assertEqual(len(report["created_ids"]["gaps"]), 1)
        data = kb.load_data()
        self.assertEqual(data["cards"][0]["id"], report["created_ids"]["cards"][0])
        self.assertEqual(data["actions"][0]["id"], report["created_ids"]["actions"][0])
        self.assertEqual(data["gaps"][0]["id"], report["created_ids"]["gaps"][0])

    def test_knowledge_response_contains_action_and_evidence_network(self):
        created = kb.create_action({
            "title": "完成一次用户访谈",
            "type": "project",
            "first_step": "发出访谈邀请",
        })
        action_id = created["action"]["id"]
        kb.update_action({
            "id": action_id,
            "operation": "complete",
            "evidence": "已发出邀请并确认访谈时间。",
            "learning": "直接邀请比继续完善提纲更能推进事情。",
        })

        network = kb.get_knowledge()["_network"]
        node_types = {node["type"] for node in network["nodes"]}
        relations = {edge["type"] for edge in network["edges"] if not edge["inferred"]}
        evidence_node = next(node for node in network["nodes"] if node["type"] == "evidence")

        self.assertIn("action", node_types)
        self.assertIn("evidence", node_types)
        self.assertIn("evidence_for", relations)
        self.assertIn("直接邀请", evidence_node["summary"])

    def test_reflection_snapshot_prevents_repeating_the_same_sources(self):
        data = kb.load_data()
        data["cards"].append({
            "id": "card-reflect",
            "title": "先验证再扩展",
            "date": kb.today(),
            "topics": ["项目"],
            "core": "真实反馈优先。",
        })
        kb.save_data(data)

        before = kb.reflection_readiness(kb.load_data())
        self.assertTrue(before["can_generate"])
        self.assertFalse(before["unchanged"])

        saved = kb.apply_reflect({"friend_words": "继续把判断放回真实行动里。"}, before)
        after = kb.reflection_readiness(kb.load_data())

        self.assertEqual(saved["source_signature"], before["source_signature"])
        self.assertEqual(saved["source_stats"]["cards"], 1)
        self.assertTrue(after["unchanged"])
        self.assertEqual(after["state"], "unchanged")

    def test_reflection_context_includes_completion_evidence(self):
        created = kb.create_action({
            "title": "让用户试用首页",
            "type": "project",
            "first_step": "发出邀请",
        })
        kb.update_action({
            "id": created["action"]["id"],
            "operation": "complete",
            "evidence": "用户独立完成了第一次记录。",
            "learning": "入口足够清楚，但价值说明仍偏抽象。",
        })

        context = kb.build_kb_context(kb.load_data(), max_cards=30)

        self.assertIn("最近完成的行动与真实证据", context)
        self.assertIn("用户独立完成了第一次记录", context)
        self.assertIn("价值说明仍偏抽象", context)

    def test_portrait_uses_traceable_observations_instead_of_scores(self):
        data = kb.load_data()
        data["thinking_style"]["patterns"] = ["面对项目压力时，习惯先拆解目标再开始行动。"]
        data["cards"] = [
            {
                "id": "card-p-1", "date": "2026-07-01", "title": "拆解项目目标",
                "core": "面对项目压力，先把大目标拆解成可以行动的小步骤。",
                "topics": ["项目", "行动"],
            },
            {
                "id": "card-p-2", "date": "2026-07-10", "title": "从第一步开始",
                "core": "项目压力出现时，继续拆解目标并开始行动。",
                "topics": ["项目", "行动"],
            },
        ]
        kb.save_data(data)

        portrait = kb.get_knowledge()["_portrait"]
        observation = portrait["observations"][0]

        self.assertEqual(observation["confidence"], "recurring")
        self.assertEqual(observation["evidence_count"], 2)
        self.assertEqual(
            {item["id"] for item in observation["evidence"]},
            {"card-p-1", "card-p-2"},
        )
        for removed_key in ("radar", "maturity", "behaviors", "growth_index"):
            self.assertNotIn(removed_key, portrait)

    def test_user_can_reject_portrait_observation_with_a_counterexample(self):
        data = kb.load_data()
        data["thinking_style"]["blindspots"] = ["遇到不同意见时容易回避表达。"]
        kb.save_data(data)
        observation_id = kb.get_knowledge()["_portrait"]["observations"][0]["id"]

        missing_note = kb.record_portrait_feedback({
            "id": observation_id,
            "judgment": "rejected",
            "note": "",
        })
        saved = kb.record_portrait_feedback({
            "id": observation_id,
            "judgment": "rejected",
            "note": "上周我主动说清楚了不同意见，并完成了沟通。",
        })
        observation = kb.get_knowledge()["_portrait"]["observations"][0]
        context = kb.build_kb_context(kb.load_data())
        portrait_block = kb.build_portrait_block(kb.load_data())

        self.assertFalse(missing_note["ok"])
        self.assertTrue(saved["ok"])
        self.assertEqual(observation["feedback"]["judgment"], "rejected")
        self.assertIn("主动说清楚", observation["feedback"]["note"])
        self.assertNotIn("可能盲区: 遇到不同意见时容易回避表达。", context)
        self.assertIn("用户对系统画像的修正（优先级最高）", context)
        self.assertIn("主动说清楚", context)
        self.assertIn("用户修正（优先级最高）", portrait_block)
        self.assertIn("下一版肖像必须删除或依据用户说明重写", portrait_block)


if __name__ == "__main__":
    unittest.main()
