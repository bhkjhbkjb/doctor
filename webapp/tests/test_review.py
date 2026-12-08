"""每周回顾测试：readiness、parse_review、apply_review、schema 迁移。"""
import unittest
from datetime import date, timedelta

import kb
import prompts


def _make_review_data():
    today = date.today()
    last_monday = (today - timedelta(days=today.weekday())).isoformat()
    return {
        "cards": [
            {"id": "c1", "date": last_monday, "title": "测试卡片", "topics": ["测试"], "core": "核心内容", "why": "为什么", "extend": ""},
        ],
        "actions": [
            {"id": "a1", "title": "测试行动", "type": "other", "why": "原因", "status": "done",
             "created_at": last_monday, "completed_at": last_monday, "evidence": []},
        ],
        "gaps": [],
        "reflections": [],
        "reviews": [],
        "conversation_memory": {"facts": [], "scene_preferences": [], "examples": [], "rule_candidates": []},
        "thinking_style": {"updated": last_monday, "patterns": [], "strengths": [], "blindspots": [], "growth": []},
        "portrait": {},
        "reading_list": [],
        "english_vocab": [],
        "retrieval_enabled": True,
        "meta": {"schema_version": 3, "created": last_monday, "last_distill": "", "last_reflect": ""},
    }


class ReviewReadinessTests(unittest.TestCase):
    def test_empty_data_returns_empty_state(self):
        data = {
            "cards": [], "actions": [], "gaps": [], "reflections": [], "reviews": [],
            "conversation_memory": {"facts": [], "scene_preferences": [], "examples": [], "rule_candidates": []},
            "thinking_style": {"updated": "", "patterns": [], "strengths": [], "blindspots": [], "growth": []},
            "portrait": {}, "reading_list": [], "english_vocab": [],
            "retrieval_enabled": True,
            "meta": {"schema_version": 3, "created": "", "last_distill": "", "last_reflect": ""},
        }
        result = kb.review_readiness(data)
        self.assertEqual(result["state"], "empty")
        self.assertFalse(result["can_generate"])

    def test_new_week_returns_ready(self):
        data = _make_review_data()
        result = kb.review_readiness(data)
        self.assertIn(result["state"], ("ready", "gathering"))
        self.assertTrue(result["can_generate"])

    def test_unchanged_signature_rejects_regeneration(self):
        data = _make_review_data()
        readiness = kb.review_readiness(data)
        # 模拟已生成本周回顾
        data["reviews"].append({
            "week": readiness["week"],
            "source_signature": readiness["source_signature"],
            "data": {}, "text": "已有回顾",
        })
        result = kb.review_readiness(data)
        self.assertEqual(result["state"], "unchanged")
        self.assertTrue(result["unchanged"])


class ParseReviewTests(unittest.TestCase):
    def test_parse_full_review_output(self):
        text = """@GROWTH
- 这周你开始行动了，完成了「每天写复盘」
- 认知上从空想转向实践
@STUCK
- 还是会对亲近的人发脾气，缺口没解决
@OLDNEW
- 上周你说「想清楚再行动」，这周你做了再说
@FOCUS
TITLE: 继续写复盘
WHY: 已经验证有效
FIRST_STEP: 固定在早上写 10 分钟
@BOOK
TITLE: 原子习惯
TITLE_EN: Atomic Habits
AUTHOR: James Clear
PRIORITY: 高
@FRIEND
继续保持，你在变好。"""
        result = prompts.parse_review(text)
        self.assertEqual(len(result["growth_seen"]), 2)
        self.assertEqual(len(result["stuck_patterns"]), 1)
        self.assertEqual(len(result["old_new"]), 1)
        self.assertEqual(len(result["focus"]), 1)
        self.assertEqual(result["focus"][0]["title"], "继续写复盘")
        self.assertEqual(len(result["books"]), 1)
        self.assertEqual(result["books"][0]["title"], "原子习惯")
        self.assertIn("变好", result["friend_words"])

    def test_parse_review_with_empty_sections(self):
        text = """@GROWTH
- 一点小进步
@FRIEND
继续加油。"""
        result = prompts.parse_review(text)
        self.assertEqual(len(result["growth_seen"]), 1)
        self.assertEqual(len(result["stuck_patterns"]), 0)
        self.assertEqual(len(result["old_new"]), 0)
        self.assertEqual(len(result["focus"]), 0)
        self.assertEqual(result["friend_words"], "继续加油。")

    def test_validate_review_drops_empty_focus(self):
        result = {"focus": [{"title": ""}, {"title": "有效重点"}], "books": [], "english_today": [],
                  "growth_seen": ["变化"], "stuck_patterns": [], "old_new": [], "friend_words": ""}
        result, warnings = prompts.validate_review_result(result)
        self.assertEqual(len(result["focus"]), 1)
        self.assertEqual(result["focus"][0]["title"], "有效重点")
        self.assertEqual(len(warnings), 1)

    def test_validate_review_all_empty_warns(self):
        result = {"focus": [], "books": [], "english_today": [],
                  "growth_seen": [], "stuck_patterns": [], "old_new": [], "friend_words": ""}
        result, warnings = prompts.validate_review_result(result)
        self.assertTrue(any(w["kind"] == "all" for w in warnings))


class SchemaMigrationTests(unittest.TestCase):
    def test_v2_to_v3_migration(self):
        data = {
            "cards": [], "actions": [], "gaps": [], "reflections": [],
            "conversation_memory": {"facts": [], "scene_preferences": [], "examples": [], "rule_candidates": []},
            "thinking_style": {"updated": "", "patterns": [], "strengths": [], "blindspots": [], "growth": []},
            "portrait": {},
            "reading_list": [], "english_vocab": [],
            "meta": {"schema_version": 2, "created": "", "last_distill": "", "last_reflect": ""},
        }
        migrated, changed = kb.migrate_data(data)
        self.assertEqual(migrated["meta"]["schema_version"], 3)
        self.assertIn("reviews", migrated)
        self.assertIn("retrieval_enabled", migrated)
        self.assertTrue(changed)


if __name__ == "__main__":
    unittest.main()
