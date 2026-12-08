"""Generate an Obsidian-compatible vault without writing outside the app."""
from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile
from collections import defaultdict

from knowledge_network import build_network


VAULT_ROOT = "心域知识库"
_INVALID_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _safe_name(value: str, fallback: str = "未命名", limit: int = 64) -> str:
    value = _INVALID_NAME.sub("-", (value or "").strip())
    value = re.sub(r"\s+", " ", value).strip(" .")
    return (value[:limit].rstrip(" .") or fallback)


def _yaml_value(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def _frontmatter(**properties) -> str:
    lines = ["---"]
    for key, value in properties.items():
        if value not in (None, "", []):
            lines.append(f"{key}: {_yaml_value(value)}")
    lines += ["---", ""]
    return "\n".join(lines)


def _link(path: str, label: str = "") -> str:
    target = path[:-3] if path.endswith(".md") else path
    return f"[[{target}|{label}]]" if label else f"[[{target}]]"


def _stable_canvas_id(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _entity_paths(data: dict) -> dict[str, str]:
    paths = {}
    for card in data.get("cards", []) or []:
        entity_id = str(card.get("id", "")).strip()
        if entity_id:
            paths[f"card:{entity_id}"] = f"认知卡片/{_safe_name(entity_id, 'card', 36)} {_safe_name(card.get('title', ''))}.md"
    for action in data.get("actions", []) or []:
        entity_id = str(action.get("id", "")).strip()
        if entity_id and action.get("status") != "archived":
            paths[f"action:{entity_id}"] = f"行动/{_safe_name(entity_id, 'action', 36)} {_safe_name(action.get('title', ''))}.md"
    for gap in data.get("gaps", []) or []:
        entity_id = str(gap.get("id", "")).strip()
        if entity_id:
            paths[f"gap:{entity_id}"] = f"知识缺口/{_safe_name(entity_id, 'gap', 36)} {_safe_name(gap.get('text', ''))}.md"
    for index, reflection in enumerate(data.get("reflections", []) or []):
        ref_id = f"reflection-{reflection.get('date', 'undated')}-{index + 1}"
        paths[f"reflection:{ref_id}"] = f"反思/{_safe_name(ref_id)}.md"
    return paths


def _relation_index(network: dict) -> dict[str, list[dict]]:
    result = defaultdict(list)
    for edge in network["edges"]:
        result[edge["source"]].append({**edge, "other": edge["target"], "direction": "out"})
        result[edge["target"]].append({**edge, "other": edge["source"], "direction": "in"})
    return result


def _relation_lines(entity_key: str, relations: dict, paths: dict) -> list[str]:
    lines = []
    labels = {
        "leads_to": "转成行动",
        "acts_on": "行动关系",
        "evidence_for": "完成证据",
        "resolves": "解决关系",
        "related": "相关认知（推测）",
    }
    for relation in relations.get(entity_key, []):
        other_path = paths.get(relation["other"])
        if not other_path:
            continue
        suffix = "，共享：" + "、".join(relation.get("topics", [])) if relation.get("topics") else ""
        lines.append(f"- **{labels.get(relation['type'], relation['label'])}**：{_link(other_path)}{suffix}")
    return lines


def _build_canvas(network: dict, paths: dict) -> str:
    nodes = []
    edges = []
    type_x = {"gap": 0, "card": 440, "action": 880, "evidence": 1320}
    type_y = defaultdict(int)
    canvas_ids = {}
    for node in network["nodes"]:
        kind = node["type"]
        canvas_id = _stable_canvas_id("node:" + node["id"])
        canvas_ids[node["id"]] = canvas_id
        y = type_y[kind] * 210
        type_y[kind] += 1
        path = paths.get(node["id"])
        if path:
            item = {"id": canvas_id, "type": "file", "file": path, "x": type_x[kind], "y": y, "width": 340, "height": 160}
        else:
            item = {"id": canvas_id, "type": "text", "text": f"**证据**\n\n{node.get('summary') or node['label']}", "x": type_x[kind], "y": y, "width": 340, "height": 160}
        item["color"] = {"gap": "1", "card": "3", "action": "4", "evidence": "5"}[kind]
        nodes.append(item)

    for edge in network["edges"]:
        source = canvas_ids.get(edge["source"])
        target = canvas_ids.get(edge["target"])
        if not source or not target:
            continue
        edges.append({
            "id": _stable_canvas_id("edge:" + edge["id"]),
            "fromNode": source,
            "toNode": target,
            "toEnd": "arrow",
            "label": edge["label"] + ("（推测）" if edge["inferred"] else ""),
        })
    return json.dumps({"nodes": nodes, "edges": edges}, ensure_ascii=False, indent=2)


def build_vault_files(data: dict) -> dict[str, str]:
    """Return vault-relative UTF-8 text files, useful for ZIP output and tests."""
    network = build_network(data)
    paths = _entity_paths(data)
    relations = _relation_index(network)
    files = {}

    topics = defaultdict(list)
    for card in data.get("cards", []) or []:
        card_id = str(card.get("id", "")).strip()
        if not card_id:
            continue
        path = paths[f"card:{card_id}"]
        clean_topics = [str(topic).strip().lstrip("#") for topic in card.get("topics", []) if str(topic).strip().lstrip("#")]
        topic_links = []
        for topic in clean_topics:
            topic_path = f"主题/{_safe_name(topic)}.md"
            topics[topic].append(path)
            topic_links.append(_link(topic_path, topic))
        body = _frontmatter(
            id=card_id, type="card", title=card.get("title", ""),
            date=card.get("date", ""), topics=clean_topics, source="心域",
        )
        body += f"# {card.get('title') or '未命名认知'}\n\n"
        if topic_links:
            body += "**主题**：" + " · ".join(topic_links) + "\n\n"
        body += f"## 核心认识\n\n{card.get('core') or '（暂无）'}\n\n"
        if card.get("why"):
            body += f"## 触发场景\n\n{card['why']}\n\n"
        if card.get("extend"):
            body += f"## 可继续验证\n\n{card['extend']}\n\n"
        relation_lines = _relation_lines(f"card:{card_id}", relations, paths)
        if relation_lines:
            body += "## 关系与反向链接\n\n" + "\n".join(relation_lines) + "\n"
        files[path] = body

    for action in data.get("actions", []) or []:
        action_id = str(action.get("id", "")).strip()
        key = f"action:{action_id}"
        if key not in paths:
            continue
        body = _frontmatter(
            id=action_id, type="action", title=action.get("title", ""),
            status=action.get("status", "active"), action_type=action.get("type", "other"),
            created=action.get("created_at", ""), due=action.get("due_date", ""),
            completed=action.get("completed_at", ""), source="心域",
        )
        checked = "x" if action.get("status") == "done" else " "
        body += f"# {action.get('title') or '未命名行动'}\n\n- [{checked}] {action.get('title') or '未命名行动'}\n\n"
        for heading, field in (("为什么做", "why"), ("第一步", "first_step"), ("完成标准", "done_when")):
            if action.get(field):
                body += f"## {heading}\n\n{action[field]}\n\n"
        evidence = action.get("evidence", []) or []
        if evidence:
            evidence_lines = []
            for item in evidence:
                evidence_lines.append(f"- **{item.get('date', '')}**：{item.get('text', '')}")
                if item.get("learning"):
                    evidence_lines.append(f"  - 新认识：{item.get('learning', '')}")
            body += "## 完成证据\n\n" + "\n".join(evidence_lines) + "\n\n"
        relation_lines = _relation_lines(key, relations, paths)
        if relation_lines:
            body += "## 关系与反向链接\n\n" + "\n".join(relation_lines) + "\n"
        files[paths[key]] = body

    for gap in data.get("gaps", []) or []:
        gap_id = str(gap.get("id", "")).strip()
        key = f"gap:{gap_id}"
        if key not in paths:
            continue
        body = _frontmatter(
            id=gap_id, type="gap", title=gap.get("text", ""),
            status=gap.get("status", "open"), date=gap.get("source", ""),
            resolved=gap.get("resolved_at", ""), source="心域",
        )
        body += f"# {gap.get('text') or '未命名缺口'}\n\n"
        if gap.get("direction"):
            body += f"## 建议验证方向\n\n{gap['direction']}\n\n"
        relation_lines = _relation_lines(key, relations, paths)
        if relation_lines:
            body += "## 关系与反向链接\n\n" + "\n".join(relation_lines) + "\n"
        files[paths[key]] = body

    for index, reflection in enumerate(data.get("reflections", []) or []):
        ref_id = f"reflection-{reflection.get('date', 'undated')}-{index + 1}"
        key = f"reflection:{ref_id}"
        body = _frontmatter(id=ref_id, type="reflection", date=reflection.get("date", ""), source="心域")
        body += f"# 成长反思 · {reflection.get('date', '')}\n\n{reflection.get('text') or '（暂无）'}\n"
        files[paths[key]] = body

    for topic, card_paths in topics.items():
        path = f"主题/{_safe_name(topic)}.md"
        files[path] = _frontmatter(type="topic", title=topic, source="心域") + f"# {topic}\n\n" + "\n".join(f"- {_link(card_path)}" for card_path in card_paths) + "\n"

    stats = network["stats"]
    recent_actions = [paths[f"action:{a['id']}"] for a in data.get("actions", []) or [] if f"action:{a.get('id', '')}" in paths and a.get("status") == "active"]
    files["心域首页.md"] = (
        _frontmatter(type="home", source="心域")
        + "# 心域知识库\n\n"
        + f"> {len(data.get('cards', []))} 条认知 · {len(recent_actions)} 个进行中行动 · {stats['explicit_edges']} 条可追溯关系\n\n"
        + "## 现在要做\n\n"
        + ("\n".join(f"- {_link(path)}" for path in recent_actions) if recent_actions else "（暂无进行中行动）")
        + "\n\n## 浏览\n\n"
        + "- [[卡片索引.base|认知卡片索引]]\n- [[行动看板.base|行动看板]]\n- [[心域知识网络.canvas|知识网络 Canvas]]\n"
    )
    files["卡片索引.base"] = """filters: 'type == \"card\"'\nproperties:\n  title:\n    displayName: \"标题\"\n  topics:\n    displayName: \"主题\"\nviews:\n  - type: table\n    name: \"全部认知\"\n    order:\n      - file.name\n      - date\n      - topics\n"""
    files["行动看板.base"] = """filters: 'type == \"action\"'\nproperties:\n  status:\n    displayName: \"状态\"\n  due:\n    displayName: \"截止日期\"\nviews:\n  - type: table\n    name: \"正在推进\"\n    filters: 'status == \"active\"'\n    order:\n      - file.name\n      - action_type\n      - due\n  - type: table\n    name: \"完成记录\"\n    filters: 'status == \"done\"'\n    order:\n      - file.name\n      - completed\n"""
    files["心域知识网络.canvas"] = _build_canvas(network, paths)
    return files


def build_vault_zip(data: dict) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for relative_path, content in sorted(build_vault_files(data).items()):
            archive.writestr(f"{VAULT_ROOT}/{relative_path}", content.encode("utf-8"))
    return buffer.getvalue()
