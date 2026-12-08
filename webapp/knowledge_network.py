"""Build a traceable knowledge network from the user's stored data."""
from collections import defaultdict


TYPE_LABELS = {
    "card": "认知",
    "action": "行动",
    "gap": "缺口",
    "evidence": "证据",
}

EDGE_LABELS = {
    "leads_to": "转成行动",
    "acts_on": "推动行动",
    "evidence_for": "完成证据",
    "resolves": "已解决",
    "related": "共享主题",
}


def _clean_topics(item: dict) -> list[str]:
    seen = set()
    topics = []
    for topic in item.get("topics", []) or []:
        topic = str(topic).strip().lstrip("#")
        if topic and topic not in seen:
            seen.add(topic)
            topics.append(topic)
    return topics


def _node(node_id: str, entity_id: str, kind: str, label: str, **extra) -> dict:
    result = {
        "id": node_id,
        "entity_id": entity_id,
        "type": kind,
        "type_label": TYPE_LABELS[kind],
        "label": (label or TYPE_LABELS[kind]).strip(),
    }
    result.update(extra)
    return result


def build_network(data: dict, related_limit: int = 3) -> dict:
    """Return typed nodes and edges. Inferred edges are always marked as such."""
    nodes = []
    edges = []
    node_ids = set()

    def add_node(item: dict) -> None:
        if item["id"] not in node_ids:
            node_ids.add(item["id"])
            nodes.append(item)

    cards = data.get("cards", []) or []
    actions = data.get("actions", []) or []
    gaps = data.get("gaps", []) or []

    for card in cards:
        card_id = str(card.get("id", "")).strip()
        if not card_id:
            continue
        add_node(_node(
            f"card:{card_id}", card_id, "card", card.get("title", "未命名认知"),
            summary=card.get("core", ""), date=card.get("date", ""),
            topics=_clean_topics(card), status="",
        ))

    action_by_id = {}
    for action in actions:
        action_id = str(action.get("id", "")).strip()
        if not action_id or action.get("status") == "archived":
            continue
        action_by_id[action_id] = action
        add_node(_node(
            f"action:{action_id}", action_id, "action", action.get("title", "未命名行动"),
            summary=action.get("first_step", ""), date=action.get("created_at", ""),
            topics=[], status=action.get("status", "active"),
        ))
        for index, evidence in enumerate(action.get("evidence", []) or []):
            evidence_id = str(evidence.get("id") or f"{action_id}-{index + 1}")
            evidence_node_id = f"evidence:{evidence_id}"
            text = (evidence.get("text") or "已记录完成证据").strip()
            learning = (evidence.get("learning") or "").strip()
            summary = text + (f"\n这次说明：{learning}" if learning else "")
            add_node(_node(
                evidence_node_id, evidence_id, "evidence",
                text if len(text) <= 42 else text[:42] + "…",
                summary=summary, date=evidence.get("date", ""), topics=[], status="done",
                action_id=action_id,
            ))
            edges.append({
                "id": f"evidence_for:{evidence_id}:{action_id}",
                "source": evidence_node_id,
                "target": f"action:{action_id}",
                "type": "evidence_for",
                "label": EDGE_LABELS["evidence_for"],
                "inferred": False,
            })

    gap_by_id = {}
    for gap in gaps:
        gap_id = str(gap.get("id", "")).strip()
        if not gap_id:
            continue
        gap_by_id[gap_id] = gap
        add_node(_node(
            f"gap:{gap_id}", gap_id, "gap", gap.get("text", "未命名缺口"),
            summary=gap.get("direction", ""), date=gap.get("source", ""),
            topics=[], status=gap.get("status", "open"),
        ))

    for action_id, action in action_by_id.items():
        source_id = str(action.get("source_id", "")).strip()
        if action.get("source_type") == "card" and f"card:{source_id}" in node_ids:
            edges.append({
                "id": f"leads_to:{source_id}:{action_id}",
                "source": f"card:{source_id}",
                "target": f"action:{action_id}",
                "type": "leads_to",
                "label": EDGE_LABELS["leads_to"],
                "inferred": False,
            })
            continue
        gap_id = source_id
        if action.get("source_type") != "gap" or gap_id not in gap_by_id:
            continue
        edges.append({
            "id": f"acts_on:{gap_id}:{action_id}",
            "source": f"gap:{gap_id}",
            "target": f"action:{action_id}",
            "type": "acts_on",
            "label": EDGE_LABELS["acts_on"],
            "inferred": False,
        })
        gap = gap_by_id[gap_id]
        if action.get("status") == "done" and gap.get("status") == "resolved":
            edges.append({
                "id": f"resolves:{action_id}:{gap_id}",
                "source": f"action:{action_id}",
                "target": f"gap:{gap_id}",
                "type": "resolves",
                "label": EDGE_LABELS["resolves"],
                "inferred": False,
            })

    # Shared topics are suggestions, not asserted knowledge. Limit degree so a broad
    # topic cannot turn the graph into a complete, unreadable mesh.
    candidates = []
    for index, left in enumerate(cards):
        left_id = str(left.get("id", "")).strip()
        left_topics = set(_clean_topics(left))
        if not left_id or not left_topics:
            continue
        for right in cards[index + 1:]:
            right_id = str(right.get("id", "")).strip()
            shared = sorted(left_topics.intersection(_clean_topics(right)))
            if right_id and shared:
                candidates.append((-len(shared), left_id, right_id, shared))

    degree = defaultdict(int)
    for _, left_id, right_id, shared in sorted(candidates):
        if degree[left_id] >= related_limit or degree[right_id] >= related_limit:
            continue
        edges.append({
            "id": f"related:{left_id}:{right_id}",
            "source": f"card:{left_id}",
            "target": f"card:{right_id}",
            "type": "related",
            "label": EDGE_LABELS["related"],
            "topics": shared,
            "inferred": True,
        })
        degree[left_id] += 1
        degree[right_id] += 1

    connected = {edge[side] for edge in edges for side in ("source", "target")}
    return {
        "nodes": nodes,
        "edges": edges,
        "stats": {
            "nodes": len(nodes),
            "explicit_edges": sum(not edge["inferred"] for edge in edges),
            "inferred_edges": sum(edge["inferred"] for edge in edges),
            "orphans": sum(node["id"] not in connected for node in nodes),
        },
    }
