"""检索模块测试：构建索引、召回、容错、评分。"""
import unittest

import retrieval


def _make_test_data():
    return {
        "cards": [
            {
                "id": "card-1",
                "date": "2026-08-01",
                "title": "对焦虑的重新定义",
                "topics": ["焦虑", "情绪调节"],
                "core": "焦虑不是敌人，是身体在告诉我某个需求没被满足",
                "why": "过去我把焦虑当问题消灭，越治越重",
                "extend": "可以区分焦虑的来源是真实威胁还是灾难化想象",
            },
            {
                "id": "card-2",
                "date": "2026-08-03",
                "title": "行动比思考更有价值",
                "topics": ["行动", "决策"],
                "core": "想清楚不如先做，做完了自然就清楚了",
                "why": "过度思考导致瘫痪",
                "extend": "",
            },
        ],
        "gaps": [
            {
                "id": "gap-1",
                "text": "为什么我总是对亲近的人发脾气",
                "direction": "区分触发点和真实需求",
                "status": "open",
                "source": "2026-08-02",
            }
        ],
        "actions": [
            {
                "id": "action-1",
                "title": "每天写 10 分钟复盘",
                "type": "habit",
                "why": "记录让变化可见",
                "status": "done",
                "created_at": "2026-08-01",
                "completed_at": "2026-08-05",
                "evidence": [
                    {"id": "ev-1", "date": "2026-08-05", "text": "连续写了 4 天", "learning": "晚上写效果不如早上"}
                ],
            }
        ],
        "reflections": [
            {"date": "2026-08-04", "text": "这周最大的变化是开始行动而不是空想", "data": {}, "text": "这周最大的变化是开始行动而不是空想"}
        ],
        "conversation_memory": {
            "facts": [
                {"id": "fact-1", "kind": "stable", "text": "我是软件工程师，远程工作", "status": "active", "updated_at": "2026-08-01T00:00:00Z"},
            ],
            "scene_preferences": [],
            "examples": [],
            "rule_candidates": [],
        },
        "retrieval_enabled": True,
        "meta": {"schema_version": 2, "created": "2026-08-01", "last_distill": "", "last_reflect": ""},
        "thinking_style": {"updated": "", "patterns": [], "strengths": [], "blindspots": [], "growth": []},
        "portrait": {},
        "reading_list": [],
        "english_vocab": [],
    }


class RetrievalTests(unittest.TestCase):
    def test_build_index_returns_candidates(self):
        data = _make_test_data()
        index = retrieval.build_index(data)
        self.assertGreaterEqual(len(index["candidates"]), 5)  # 2 cards + 1 gap + 1 action + 1 evidence + 1 fact + 1 reflection

    def test_retrieve_chinese_exact_match(self):
        data = _make_test_data()
        index = retrieval.build_index(data)
        results = retrieval.retrieve(index, "焦虑", k=5)
        self.assertTrue(results, "应该召回含焦虑的卡片")
        titles = [r["title"] for r in results]
        self.assertTrue(any("焦虑" in t for t in titles), f"应包含焦虑卡片，实际召回: {titles}")

    def test_retrieve_chinese_partial_match(self):
        data = _make_test_data()
        index = retrieval.build_index(data)
        results = retrieval.retrieve(index, "行动 思考", k=5)
        self.assertTrue(any(r["title"] == "行动比思考更有价值" for r in results),
                        "应通过主题词召回行动卡片")

    def test_retrieve_gap_by_content(self):
        data = _make_test_data()
        index = retrieval.build_index(data)
        results = retrieval.retrieve(index, "发脾气", k=5)
        self.assertTrue(any(r["type"] == "gap" for r in results), "应召回缺口记录")

    def test_retrieve_finds_fact(self):
        data = _make_test_data()
        index = retrieval.build_index(data)
        results = retrieval.retrieve(index, "工程师 远程工作", k=5)
        self.assertTrue(any(r["type"] == "fact" for r in results), "应召回个人事实")

    def test_retrieve_respects_types_filter(self):
        data = _make_test_data()
        index = retrieval.build_index(data)
        results = retrieval.retrieve(index, "行动", k=10, types=["card"])
        self.assertTrue(all(r["type"] == "card" for r in results), "应只返回卡片类型")

    def test_retrieve_no_results_returns_empty(self):
        data = _make_test_data()
        index = retrieval.build_index(data)
        results = retrieval.retrieve(index, "xyzxyz 完全无关的查询", k=5)
        self.assertEqual(results, [], "无关查询应返回空列表")

    def test_scored_context_has_refs(self):
        data = _make_test_data()
        index = retrieval.build_index(data)
        results = retrieval.retrieve(index, "焦虑", k=3)
        ctx = retrieval.scored_context(results)
        self.assertIn("[S1]", ctx)
        self.assertIn("引用规则", ctx)

    def test_scored_context_empty_returns_empty(self):
        self.assertEqual(retrieval.scored_context([]), "")

    def test_ref_format_unique(self):
        data = _make_test_data()
        index = retrieval.build_index(data)
        results = retrieval.retrieve(index, "行动 焦虑 思考", k=5)
        refs = [r["ref"] for r in results]
        self.assertEqual(len(refs), len(set(refs)), "每个编号应唯一")

    def test_empty_index_returns_empty(self):
        self.assertEqual(retrieval.retrieve({"candidates": [], "df": {}, "N": 0}, "测试"), [])

    def test_min_score_filters_weak_matches(self):
        data = _make_test_data()
        index = retrieval.build_index(data)
        results = retrieval.retrieve(index, "焦虑", k=10, min_score=0.5)
        for r in results:
            self.assertGreaterEqual(r["score"], 0.5)


if __name__ == "__main__":
    unittest.main()
