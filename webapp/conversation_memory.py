"""轻量、透明、可撤销的个人对话记忆。

不依赖向量数据库；只保存用户事实、分场景规则和经过用户反馈的回复示例。
所有函数都只操作传入的数据对象，磁盘读写由 kb.py 负责。
"""
from __future__ import annotations

import copy
import re
import time


SCENES = {
    "emotional": "情绪低落",
    "relationship": "关系沟通",
    "technical": "技术讨论",
    "decision": "决策判断",
    "casual": "普通闲聊",
    "general": "一般讨论",
}

FACT_KINDS = {
    "stable": "稳定事实",
    "goal": "目标与正在推进",
    "boundary": "明确边界",
}

DEFAULT_SCENE_RULES = {
    "emotional": "先回应用户提到的具体处境；少分析，不急着给行动，也不要例行安慰或升华。",
    "relationship": "先分清事实、感受和推断；不要替任何一方读心，需要时可以温和指出矛盾。",
    "technical": "展开关键因果和实现边界；信息较多时可以结构化，不用情绪化铺垫。",
    "decision": "直接指出选择、风险和代价，可以有依据地反驳；最后只给最关键的下一步。",
    "casual": "自然、简短地回应，不总结、不升华，也不强行把闲聊变成建议。",
    "general": "先回答眼前问题，再按复杂度展开；避免固定的共情、分析、建议三段式。",
}

FEEDBACK_REASONS = {
    "preachy": ("太像说教", "不要使用教育、规训或居高临下的口吻，也不要替用户宣布人生结论。"),
    "misunderstood": ("理解偏了", "紧扣用户实际说出的细节；不确定时先确认，不补写动机、经历或心理活动。"),
    "overanalyzed": ("分析过度", "先回应此刻最重要的一点；除非用户追问，不要把简单处境层层拆解。"),
    "templated": ("太像模板", "改变开头、推进和收束方式，不套用固定共情句、总结句或例行鼓励。"),
    "shallow": ("没有深度", "不能只改写用户原话；需要解释关键因果、矛盾或判断依据。"),
    "action_too_soon": ("过早给建议", "先把处境理解准确，用户没有问怎么办时不要急着给行动清单。"),
    "too_long": ("太长", "删掉重复解释和无关铺垫，保留真正影响判断的内容。"),
    "too_short": ("太短", "补足判断依据和必要的因果，不要用几句泛泛回应草草结束。"),
}

_OLD_REASON_MAP = {
    "too_roundabout": "preachy",
    "too_soft": "preachy",
    "too_harsh": "preachy",
    "too_structured": "templated",
    "needs_action": "action_too_soon",
    "not_personal": "misunderstood",
    "too_long": "too_long",
    "too_short": "too_short",
}

_SCENE_KEYWORDS = {
    "relationship": ("关系", "伴侣", "男友", "女友", "丈夫", "妻子", "朋友", "父母", "家人", "同事", "沟通", "争吵", "冲突", "分手", "信任", "边界"),
    "emotional": ("难过", "伤心", "疲惫", "累", "焦虑", "害怕", "孤独", "失望", "泄气", "愤怒", "委屈", "崩溃", "迷茫", "压力", "情绪", "不开心"),
    "technical": ("代码", "程序", "模型", "接口", "数据库", "服务器", "部署", "算法", "架构", "前端", "后端", "python", "javascript", "api", "github", "deepseek"),
    "decision": ("选择", "决定", "要不要", "是否", "权衡", "利弊", "风险", "规划", "计划", "方案", "策略", "优先级", "怎么办"),
    "casual": ("你好", "早上好", "晚上好", "谢谢", "晚安", "哈哈", "随便聊", "聊聊天"),
}


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _new_id(prefix: str) -> str:
    return f"{prefix}-{time.time_ns()}"


def default_memory() -> dict:
    return {
        "facts": [],
        "scene_preferences": [
            {
                "id": f"scene-default-{scene}",
                "scene": scene,
                "rule": rule,
                "source": {"type": "system_default", "label": "系统初始规则"},
                "status": "active",
                "created_at": "",
                "updated_at": "",
            }
            for scene, rule in DEFAULT_SCENE_RULES.items()
        ],
        "examples": [],
        "rule_candidates": [],
    }


def ensure_memory(data: dict) -> tuple[dict, bool]:
    current = data.get("conversation_memory")
    if not isinstance(current, dict):
        data["conversation_memory"] = default_memory()
        return data["conversation_memory"], True
    changed = False
    defaults = default_memory()
    for key in ("facts", "scene_preferences", "examples", "rule_candidates"):
        if not isinstance(current.get(key), list):
            current[key] = copy.deepcopy(defaults[key])
            changed = True
    existing_ids = {
        item.get("id") for item in current["scene_preferences"]
        if isinstance(item, dict)
    }
    for item in defaults["scene_preferences"]:
        if item["id"] not in existing_ids:
            current["scene_preferences"].append(copy.deepcopy(item))
            changed = True
    return current, changed


def classify_scene(text: str) -> dict:
    value = str(text or "").strip()
    lowered = value.lower()
    scores = {
        scene: sum(1 for keyword in keywords if keyword in lowered)
        for scene, keywords in _SCENE_KEYWORDS.items()
    }
    priority = ("relationship", "emotional", "technical", "decision", "casual")
    scene = max(priority, key=lambda item: (scores[item], -priority.index(item)))
    if scores[scene] == 0:
        scene = "casual" if len(value) <= 36 else "general"
    return {"id": scene, "label": SCENES[scene], "scores": scores}


def _terms(text: str) -> set[str]:
    value = str(text or "").lower()
    words = set(re.findall(r"[a-z0-9_]{2,}", value))
    chinese = "".join(char if "\u4e00" <= char <= "\u9fff" else " " for char in value)
    for chunk in chinese.split():
        if len(chunk) <= 2:
            words.add(chunk)
        else:
            words.update(chunk[index:index + 2] for index in range(len(chunk) - 1))
    return {item for item in words if item}


def _active(items: list) -> list[dict]:
    return [
        item for item in items
        if isinstance(item, dict) and item.get("status", "active") == "active"
    ]


def runtime_context(data: dict, user_text: str) -> dict:
    memory, _ = ensure_memory(data)
    scene = classify_scene(user_text)
    scene_id = scene["id"]
    query_terms = _terms(user_text)

    ranked_facts = []
    for fact in _active(memory["facts"]):
        fact_terms = _terms(fact.get("text", ""))
        overlap = len(query_terms & fact_terms)
        scenes = fact.get("scenes") or []
        score = overlap * 5
        if scene_id in scenes or "general" in scenes:
            score += 4
        if fact.get("kind") == "boundary":
            score += 2
        if fact.get("kind") == "goal" and scene_id in {"technical", "decision"}:
            score += 1
        if score > 0:
            ranked_facts.append((score, fact.get("updated_at", ""), fact.get("id", ""), fact))
    facts = [item for _, _, _, item in sorted(ranked_facts, reverse=True)[:4]]

    preferences = [
        item for item in _active(memory["scene_preferences"])
        if item.get("scene") in {scene_id, "general"}
    ]
    personal_preferences = sorted(
        (
            item for item in preferences
            if item.get("source", {}).get("type") != "system_default"
        ),
        key=lambda item: (item.get("updated_at", ""), item.get("id", "")),
        reverse=True,
    )
    default_preferences = [
        item for item in preferences
        if item.get("source", {}).get("type") == "system_default"
    ]
    preferences = (personal_preferences + default_preferences)[:4]

    ranked_examples = []
    for example in _active(memory["examples"]):
        if example.get("verdict") != "approved" or example.get("scene") != scene_id:
            continue
        overlap = len(query_terms & _terms(example.get("user_text", "")))
        ranked_examples.append((overlap, example.get("created_at", ""), example.get("id", ""), example))
    approved_example = (
        sorted(ranked_examples, reverse=True)[0][3]
        if ranked_examples else None
    )

    lines = [
        f"【当前对话场景】{scene['label']}。场景判断只用于选择回答方式，不代表对用户下心理结论。"
    ]
    if facts:
        lines.append("【与本轮相关、由用户保留的事实与目标】")
        lines.extend(f"- {item.get('text', '')}" for item in facts)
    if preferences:
        lines.append("【这个场景的对话偏好】")
        lines.extend(f"- {item.get('rule', '')}" for item in preferences)
    if approved_example:
        lines.extend([
            "【用户曾明确保留的一种相似回法】",
            "只借鉴它的回应动作、节奏和判断力度；不要照抄句子，也不要把旧情境当成当前事实。",
            f"当时用户：{str(approved_example.get('user_text', ''))[:400]}",
            f"当时认可的回复：{str(approved_example.get('assistant_text', ''))[:700]}",
        ])
    lines.append("以上记忆都是参考；若与用户当前明确表达冲突，以当前表达为准。")
    return {
        "scene": scene,
        "facts": facts,
        "preferences": preferences,
        "example": approved_example,
        "prompt": "\n".join(lines),
    }


def _clean_text(value, maximum: int, field: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"{field}不能为空。")
    return text[:maximum]


def _scene(value: str, allow_general: bool = True) -> str:
    scene = str(value or "").strip()
    allowed = set(SCENES)
    if not allow_general:
        allowed.discard("general")
    if scene not in allowed:
        raise ValueError("对话场景无效。")
    return scene


def _find(items: list, item_id: str) -> dict:
    item = next((entry for entry in items if entry.get("id") == item_id), None)
    if not item:
        raise ValueError("找不到这条对话记忆。")
    return item


def apply_operation(data: dict, payload: dict) -> dict:
    memory, _ = ensure_memory(data)
    operation = str(payload.get("operation", "")).strip()
    now = _now()

    if operation == "add_fact":
        kind = str(payload.get("kind", "stable"))
        if kind not in FACT_KINDS:
            raise ValueError("事实类型无效。")
        scene = _scene(payload.get("scene", "general"))
        item = {
            "id": _new_id("fact"),
            "kind": kind,
            "text": _clean_text(payload.get("text"), 500, "事实内容"),
            "scenes": [scene],
            "source": {"type": "manual", "label": "用户手动添加"},
            "status": "active",
            "created_at": now,
            "updated_at": now,
        }
        memory["facts"].append(item)
    elif operation == "edit_fact":
        item = _find(memory["facts"], str(payload.get("id", "")))
        kind = str(payload.get("kind", item.get("kind", "stable")))
        if kind not in FACT_KINDS:
            raise ValueError("事实类型无效。")
        item.update({
            "kind": kind,
            "text": _clean_text(payload.get("text"), 500, "事实内容"),
            "scenes": [_scene(payload.get("scene", "general"))],
            "updated_at": now,
        })
    elif operation in {"archive_fact", "restore_fact"}:
        item = _find(memory["facts"], str(payload.get("id", "")))
        item["status"] = "archived" if operation == "archive_fact" else "active"
        item["updated_at"] = now
    elif operation == "delete_fact":
        item = _find(memory["facts"], str(payload.get("id", "")))
        memory["facts"].remove(item)
    elif operation == "add_rule":
        scene = _scene(payload.get("scene", "general"))
        item = {
            "id": _new_id("rule"),
            "scene": scene,
            "rule": _clean_text(payload.get("rule"), 500, "对话规则"),
            "source": {"type": "manual", "label": "用户手动添加"},
            "status": "active",
            "created_at": now,
            "updated_at": now,
        }
        memory["scene_preferences"].append(item)
    elif operation == "edit_rule":
        item = _find(memory["scene_preferences"], str(payload.get("id", "")))
        item.update({
            "scene": _scene(payload.get("scene", item.get("scene", "general"))),
            "rule": _clean_text(payload.get("rule"), 500, "对话规则"),
            "updated_at": now,
        })
        if item.get("source", {}).get("type") == "system_default":
            item["source"] = {"type": "manual_edit", "label": "用户修改了初始规则"}
    elif operation in {"archive_rule", "restore_rule"}:
        item = _find(memory["scene_preferences"], str(payload.get("id", "")))
        item["status"] = "archived" if operation == "archive_rule" else "active"
        item["updated_at"] = now
    elif operation == "delete_rule":
        item = _find(memory["scene_preferences"], str(payload.get("id", "")))
        if str(item.get("id", "")).startswith("scene-default-"):
            raise ValueError("系统初始规则可以停用，但不能永久删除。")
        memory["scene_preferences"].remove(item)
    elif operation == "accept_candidate":
        candidate = _find(memory["rule_candidates"], str(payload.get("id", "")))
        if candidate.get("status") != "pending":
            raise ValueError("这条候选规则已经处理过了。")
        item = {
            "id": _new_id("rule"),
            "scene": candidate["scene"],
            "rule": _clean_text(payload.get("rule") or candidate.get("rule"), 500, "对话规则"),
            "source": {
                "type": "feedback_pattern",
                "label": f"由 {len(candidate.get('feedback_ids', []))} 次反馈归纳并经用户确认",
                "feedback_ids": list(candidate.get("feedback_ids", [])),
            },
            "status": "active",
            "created_at": now,
            "updated_at": now,
        }
        memory["scene_preferences"].append(item)
        candidate["status"] = "accepted"
        candidate["resolved_at"] = now
    elif operation == "dismiss_candidate":
        candidate = _find(memory["rule_candidates"], str(payload.get("id", "")))
        candidate["status"] = "dismissed"
        candidate["resolved_at"] = now
        item = candidate
    elif operation in {"archive_example", "restore_example"}:
        item = _find(memory["examples"], str(payload.get("id", "")))
        item["status"] = "archived" if operation == "archive_example" else "active"
        item["updated_at"] = now
    elif operation == "delete_example":
        item = _find(memory["examples"], str(payload.get("id", "")))
        memory["examples"].remove(item)
    else:
        raise ValueError("不支持的对话记忆操作。")
    return {"ok": True, "item": item, "memory": public_view(data)}


def _normalize_reasons(payload: dict) -> list[str]:
    raw = payload.get("reasons")
    if raw is None:
        raw = [_OLD_REASON_MAP.get(tag, tag) for tag in (payload.get("tags") or [])]
    if not isinstance(raw, list):
        raise ValueError("改进原因格式无效。")
    return list(dict.fromkeys(
        str(reason) for reason in raw if str(reason) in FEEDBACK_REASONS
    ))


def record_feedback(data: dict, payload: dict) -> dict:
    memory, _ = ensure_memory(data)
    raw_rating = str(payload.get("rating", "")).strip()
    rating = {"helpful": "approved", "improve": "rejected"}.get(raw_rating, raw_rating)
    if rating not in {"approved", "rejected"}:
        raise ValueError("反馈类型无效。")
    user_text = _clean_text(payload.get("user_text") or "（未保存当时问题）", 1000, "用户问题")
    assistant_text = _clean_text(
        payload.get("assistant_text") or payload.get("assistant_excerpt"),
        2000,
        "回复内容",
    )
    scene = classify_scene(user_text)["id"]
    reasons = _normalize_reasons(payload) if rating == "rejected" else []
    note = str(payload.get("note", "")).strip()[:500] if rating == "rejected" else ""
    message_id = str(payload.get("message_id", "")).strip()[:120]
    now = _now()
    example = {
        "id": _new_id("example"),
        "message_id": message_id,
        "scene": scene,
        "verdict": rating,
        "user_text": user_text,
        "assistant_text": assistant_text,
        "reasons": reasons,
        "note": note,
        "replacement_for": str(payload.get("replacement_for", ""))[:120],
        "source": {"type": "explicit_feedback", "label": "用户对这条回复的明确反馈"},
        "status": "active",
        "created_at": now,
        "updated_at": now,
    }
    existing = next((
        index for index, item in enumerate(memory["examples"])
        if message_id and item.get("message_id") == message_id
    ), None)
    if existing is None:
        memory["examples"].append(example)
    else:
        example["id"] = memory["examples"][existing].get("id") or example["id"]
        memory["examples"][existing] = example
    memory["examples"] = memory["examples"][-100:]

    # 反馈允许改判。若某条尚未确认的候选已经不再有三条负反馈支撑，
    # 就撤回候选；用户已经明确采用的长期规则不受影响。
    for pending in memory["rule_candidates"]:
        if pending.get("status") != "pending":
            continue
        matching_count = sum(
            1 for item in memory["examples"]
            if item.get("status", "active") == "active"
            and item.get("verdict") == "rejected"
            and item.get("scene") == pending.get("scene")
            and pending.get("trigger_reason") in (item.get("reasons") or [])
        )
        if matching_count < 3:
            pending["status"] = "withdrawn"
            pending["resolved_at"] = now

    candidate = None
    if rating == "rejected":
        for reason in reasons:
            matches = [
                item for item in memory["examples"]
                if item.get("status", "active") == "active"
                and item.get("verdict") == "rejected"
                and item.get("scene") == scene
                and reason in (item.get("reasons") or [])
            ]
            if len(matches) < 3:
                continue
            already_exists = any(
                item.get("scene") == scene
                and item.get("trigger_reason") == reason
                and item.get("status") in {"pending", "accepted"}
                for item in memory["rule_candidates"]
            )
            if already_exists:
                continue
            candidate = {
                "id": _new_id("candidate"),
                "scene": scene,
                "rule": FEEDBACK_REASONS[reason][1],
                "trigger_reason": reason,
                "feedback_ids": [item["id"] for item in matches[-3:]],
                "source": {"type": "feedback_pattern", "label": "同一场景累计出现 3 次相似反馈"},
                "status": "pending",
                "created_at": now,
            }
            memory["rule_candidates"].append(candidate)
            break
    return {
        "ok": True,
        "example": example,
        "candidate": candidate,
        "scene": {"id": scene, "label": SCENES[scene]},
        "message": "已保留这种回法。" if rating == "approved" else "已记录问题，正在准备另一种回复。",
    }


def revision_instruction(reasons: list, note: str = "") -> str:
    clean_reasons = [reason for reason in reasons if reason in FEEDBACK_REASONS]
    labels = "；".join(FEEDBACK_REASONS[reason][0] for reason in clean_reasons)
    guidance = "；".join(FEEDBACK_REASONS[reason][1] for reason in clean_reasons)
    lines = [
        "请认真重新回答我刚才的问题。上一版不要沿用原句或原结构。",
        f"需要改进：{labels or '换一种理解和表达方式'}。",
    ]
    if guidance:
        lines.append("本次调整要求：" + guidance)
    if str(note or "").strip():
        lines.append("我的补充说明：" + str(note).strip()[:500])
    return "\n".join(lines)


def public_view(data: dict) -> dict:
    memory, _ = ensure_memory(data)
    return {
        "scenes": [{"id": key, "label": value} for key, value in SCENES.items()],
        "fact_kinds": [{"id": key, "label": value} for key, value in FACT_KINDS.items()],
        "feedback_reasons": [
            {"id": key, "label": value[0]} for key, value in FEEDBACK_REASONS.items()
        ],
        "facts": copy.deepcopy(memory["facts"]),
        "scene_preferences": copy.deepcopy(memory["scene_preferences"]),
        "examples": copy.deepcopy(memory["examples"]),
        "rule_candidates": copy.deepcopy(memory["rule_candidates"]),
        "privacy": "这些内容只属于当前账号；运行时最多取 4 条相关事实、当前场景规则和 1 个认可示例。",
    }
