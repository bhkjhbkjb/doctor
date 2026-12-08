import copy
import io
import json
import unittest
import zipfile

import kb
import obsidian_export
from knowledge_network import build_network


class KnowledgeNetworkTests(unittest.TestCase):
    def sample_data(self):
        data = copy.deepcopy(kb.DEFAULT_DATA)
        data["cards"] = [
            {"id": "card-1", "date": "2026-07-15", "title": "先验证再扩张", "topics": ["项目"], "core": "先获得真实反馈。", "why": "避免空想", "extend": "访谈用户"},
            {"id": "card-2", "date": "2026-07-16", "title": "反馈应进入下一步", "topics": ["项目"], "core": "反馈要改变行动。", "why": "形成闭环", "extend": "记录证据"},
        ]
        data["gaps"] = [{"id": "gap-1", "text": "用户是否愿意使用", "direction": "访谈一人", "status": "resolved", "source": "2026-07-15", "action_id": "action-1"}]
        data["actions"] = [{
            "id": "action-1", "title": "完成一次访谈", "type": "project", "why": "验证需求",
            "first_step": "发出邀请", "done_when": "拿到反馈", "due_date": "", "status": "done",
            "source_type": "gap", "source_id": "gap-1", "created_at": "2026-07-15", "completed_at": "2026-07-16",
            "evidence": [{"id": "evidence-1", "date": "2026-07-16", "text": "访谈完成，对方愿意继续试用。"}],
        }]
        return data


    def test_network_distinguishes_explicit_and_inferred_edges(self):
        network = build_network(self.sample_data())
        edge_types = {edge["type"] for edge in network["edges"]}
        self.assertTrue({"acts_on", "evidence_for", "resolves", "related"}.issubset(edge_types))
        related = next(edge for edge in network["edges"] if edge["type"] == "related")
        self.assertTrue(related["inferred"])
        self.assertGreaterEqual(network["stats"]["explicit_edges"], 3)

    def test_export_contains_atomic_notes_bases_canvas_and_links(self):
        files = obsidian_export.build_vault_files(self.sample_data())
        card_paths = [path for path in files if path.startswith("认知卡片/")]
        self.assertEqual(len(card_paths), 2)
        self.assertIn("行动看板.base", files)
        self.assertIn("心域知识网络.canvas", files)
        self.assertIn("type: \"card\"", files[card_paths[0]])
        self.assertIn("[[主题/项目|项目]]", files[card_paths[0]])
        self.assertIn("相关认知（推测）", files[card_paths[0]])
        canvas = json.loads(files["心域知识网络.canvas"])
        self.assertTrue(canvas["nodes"])
        self.assertTrue(canvas["edges"])
        node_ids = {node["id"] for node in canvas["nodes"]}
        all_ids = [item["id"] for item in canvas["nodes"] + canvas["edges"]]
        self.assertEqual(len(all_ids), len(set(all_ids)))
        self.assertTrue(all(edge["fromNode"] in node_ids and edge["toNode"] in node_ids for edge in canvas["edges"]))

    def test_zip_stays_under_single_vault_root(self):
        payload = obsidian_export.build_vault_zip(self.sample_data())
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            names = archive.namelist()
        self.assertTrue(names)
        self.assertTrue(all(name.startswith("心域知识库/") for name in names))
        self.assertFalse(any(".." in name.split("/") for name in names))


if __name__ == "__main__":
    unittest.main()
