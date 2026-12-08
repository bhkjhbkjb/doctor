"""知识库数据层：data.json 读写、合并沉淀/反思结果、生成 Markdown、统计、飞书推送。

data.json 是应用的结构化数据源（前端可视化读它）；每次写入同时再生成人类可读的
Markdown 到 knowledge/ 各目录，让旧的 Claude skill 和手动翻阅也保持一致。
"""
import base64
import hashlib
import hmac
import json
import shutil
import time
import urllib.request
import urllib.error
from datetime import date, timedelta
from pathlib import Path

from threading import RLock

import auth
import conversation_memory
import knowledge_network
import retrieval
from storage import atomic_write_text

ROOT = Path(__file__).resolve().parents[1]
KNOWLEDGE = ROOT / "knowledge"
USERS_DIR = KNOWLEDGE / "users"                      # 每个用户一个子文件夹
DATA_FILE = KNOWLEDGE / "data.json"                  # 旧的全局数据（站长会继承它）
CONFIG_FILE = KNOWLEDGE / "config.json"              # 全局配置（DeepSeek 等，所有人共用）

_lock = RLock()
SCHEMA_VERSION = 3


# ---------------------------------------------------------------------------
# 每用户数据隔离：所有读写都落到 knowledge/users/<用户id>/ 里
# ---------------------------------------------------------------------------
def _user_root() -> Path:
    """当前登录用户的数据文件夹。没有登录上下文时回退到旧的全局目录（兼容本地单人调试）。"""
    uid = auth.current_user_id()
    if uid is None:
        return KNOWLEDGE
    d = USERS_DIR / str(uid)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _data_file() -> Path:
    return _user_root() / "data.json"


def ensure_user_data(user: dict) -> None:
    """用户首次访问时，把他的数据文件夹准备好。
    如果他是“站长”（邮箱匹配 .env 的 OWNER_EMAIL），且还没有自己的数据，
    就把项目原有的全局 data.json / 回忆迁移给他，让他不丢历史。其他人从空白开始。"""
    root = USERS_DIR / str(user["id"])
    root.mkdir(parents=True, exist_ok=True)
    data_file = root / "data.json"
    if data_file.exists():
        return  # 已初始化
    if auth.is_owner(user.get("email", "")) and DATA_FILE.exists():
        shutil.copy2(DATA_FILE, data_file)
        # 同时迁移回忆（含照片）
        legacy_mem = KNOWLEDGE / "memories"
        target_mem = root / "memories"
        if legacy_mem.exists() and not target_mem.exists():
            shutil.copytree(legacy_mem, target_mem)
    else:
        # 普通用户：建一份空白数据
        empty = json.loads(json.dumps(DEFAULT_DATA))
        empty["meta"]["created"] = today()
        atomic_write_text(data_file, json.dumps(empty, ensure_ascii=False, indent=2))

DEFAULT_DATA = {
    "cards": [],
    "actions": [],
    "thinking_style": {"updated": "", "patterns": [], "strengths": [], "blindspots": [], "growth": []},
    "gaps": [],
    "reading_list": [],
    "english_vocab": [],
    "reflections": [],
    "chat": [],
    "conversation_memory": conversation_memory.default_memory(),
    # 认知肖像可选覆盖：若沉淀引擎写入了结构化评分（radar/modes/behaviors/maturity），
    # compute_portrait 会优先采用；否则全部由现有数据派生。
    "reviews": [],
    "portrait": {},
    "retrieval_enabled": True,
    "meta": {
        "schema_version": SCHEMA_VERSION,
        "created": "",
        "last_distill": "",
        "last_reflect": "",
    },
}

def today() -> str:
    return date.today().isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}-{int(time.time() * 1000)}-{int.from_bytes(time.time_ns().to_bytes(8, 'big')[-2:], 'big') % 1000}"


# ---------------------------------------------------------------------------
# 配置 / 数据读写
# ---------------------------------------------------------------------------
def load_config() -> dict:
    if not CONFIG_FILE.exists():
        return {}
    return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))


def _merge_defaults(target: dict, defaults: dict) -> bool:
    changed = False
    for key, value in defaults.items():
        if key not in target:
            target[key] = json.loads(json.dumps(value))
            changed = True
        elif isinstance(value, dict) and isinstance(target[key], dict):
            changed = _merge_defaults(target[key], value) or changed
    return changed


def migrate_data(data: dict) -> tuple[dict, bool]:
    """Upgrade one data document in memory and report whether it changed."""
    if not isinstance(data, dict):
        raise ValueError("知识库数据格式无效：根节点必须是对象。")
    meta = data.setdefault("meta", {})
    if not isinstance(meta, dict):
        raise ValueError("知识库数据格式无效：meta 必须是对象。")
    try:
        version = int(meta.get("schema_version", 0))
    except (TypeError, ValueError) as error:
        raise ValueError("知识库 schema_version 无效。") from error
    if version > SCHEMA_VERSION:
        raise ValueError(
            f"知识库版本 {version} 高于当前程序支持的 {SCHEMA_VERSION}，请先升级程序。"
        )

    changed = _merge_defaults(data, DEFAULT_DATA)
    if version < 1:
        meta["schema_version"] = 1
        changed = True
        version = 1
    _, memory_changed = conversation_memory.ensure_memory(data)
    changed = memory_changed or changed
    if version < 2:
        meta["schema_version"] = 2
        changed = True
        version = 2
    if version < 3:
        meta["schema_version"] = 3
        if "reviews" not in data:
            data["reviews"] = []
            changed = True
        if "retrieval_enabled" not in data:
            data["retrieval_enabled"] = True
            changed = True
        version = 3
    return data, changed


def migrate_data_file(data_file: Path) -> bool:
    """Upgrade a JSON data file atomically. Returns True when it was rewritten."""
    data_file = Path(data_file)
    data = json.loads(data_file.read_text(encoding="utf-8"))
    data, changed = migrate_data(data)
    if changed:
        atomic_write_text(data_file, json.dumps(data, ensure_ascii=False, indent=2))
    return changed


def load_data() -> dict:
    data_file = _data_file()
    if not data_file.exists():
        data = json.loads(json.dumps(DEFAULT_DATA))
        data["meta"]["created"] = today()
        return data
    data = json.loads(data_file.read_text(encoding="utf-8"))
    data, changed = migrate_data(data)
    if changed:
        atomic_write_text(data_file, json.dumps(data, ensure_ascii=False, indent=2))
    return data


def save_data(data: dict) -> None:
    data_file = _data_file()
    data_file.parent.mkdir(parents=True, exist_ok=True)
    data, _ = migrate_data(data)
    atomic_write_text(data_file, json.dumps(data, ensure_ascii=False, indent=2))


# ---------------------------------------------------------------------------
# 给提示词用的紧凑上下文
# ---------------------------------------------------------------------------
def _portrait_observation_id(kind: str, text: str) -> str:
    return "portrait-" + hashlib.sha256(
        f"{kind}|{text}".encode("utf-8")
    ).hexdigest()[:16]


def _portrait_corrections(data: dict) -> list[dict]:
    """Return user corrections that still match an active portrait observation."""
    thinking = data.get("thinking_style", {}) or {}
    feedback = (data.get("portrait", {}) or {}).get("feedback", {}) or {}
    corrections = []
    for kind in ("patterns", "strengths", "blindspots", "growth"):
        for raw_text in thinking.get(kind, []) or []:
            text = (raw_text or "").strip()
            if not text:
                continue
            observation_id = _portrait_observation_id(kind, text)
            judgment = feedback.get(observation_id, {}) or {}
            note = (judgment.get("note") or "").strip()
            if judgment.get("judgment") == "rejected" and note:
                corrections.append({
                    "id": observation_id,
                    "kind": kind,
                    "original": text,
                    "note": note,
                })
    return corrections


def build_kb_context(data: dict, max_cards: int = 15) -> str:
    parts = []
    ts = data.get("thinking_style", {})
    corrections = _portrait_corrections(data)
    corrected_ids = {item["id"] for item in corrections}

    def visible_portrait_items(kind: str, limit: int) -> list[str]:
        return [
            text for text in (
                (item or "").strip()
                for item in ts.get(kind, []) or []
            )
            if text and _portrait_observation_id(kind, text) not in corrected_ids
        ][:limit]

    patterns = visible_portrait_items("patterns", 6)
    strengths = visible_portrait_items("strengths", 5)
    blindspots = visible_portrait_items("blindspots", 5)
    if patterns or strengths or blindspots:
        parts.append("【思考模式画像】")
        if patterns:
            parts.append("惯用模式: " + "；".join(patterns))
        if strengths:
            parts.append("优势: " + "；".join(strengths))
        if blindspots:
            parts.append("可能盲区: " + "；".join(blindspots))

    if corrections:
        parts.append("\n【用户对系统画像的修正（优先级最高）】")
        parts.append("以下内容由用户亲自纠正。不要继续把原观察当作事实，也不要在回答中重复强化它。")
        for item in corrections:
            parts.append(
                f"- 系统原观察：{item['original']}；用户说明：{item['note']}"
            )

    cards = data.get("cards", [])
    if cards:
        parts.append(f"\n【近期认知卡片】（共 {len(cards)} 张，列最近 {min(max_cards, len(cards))} 张）")
        for c in cards[-max_cards:]:
            topics = " ".join(c.get("topics", []))
            parts.append(f"- [{c.get('date','')}] {c.get('title','')} {topics}：{c.get('core','')}")

    open_gaps = [g for g in data.get("gaps", []) if g.get("status") != "resolved"]
    if open_gaps:
        parts.append("\n【待解决的知识缺口】")
        for g in open_gaps[:12]:
            parts.append(f"- {g.get('text','')}（建议：{g.get('direction','')}）")

    active_actions = [a for a in data.get("actions", []) if a.get("status") == "active"]
    if active_actions:
        parts.append("\n【正在推进的行动】（给建议时避免重复创建同一件事）")
        for a in active_actions[:8]:
            step = f"；第一步：{a.get('first_step', '')}" if a.get("first_step") else ""
            parts.append(f"- {a.get('title', '')}{step}")

    completed_actions = [
        a for a in data.get("actions", [])
        if a.get("status") == "done" and a.get("evidence")
    ][-10:]
    if completed_actions:
        parts.append("\n【最近完成的行动与真实证据】（判断成长时优先依据这些记录）")
        for action in completed_actions:
            evidence_parts = []
            for item in action.get("evidence", [])[-3:]:
                evidence = (item.get("text") or "").strip()
                learning = (item.get("learning") or "").strip()
                if evidence:
                    evidence_parts.append(evidence)
                if learning:
                    evidence_parts.append(f"新认识：{learning}")
            details = "；".join(evidence_parts)
            parts.append(f"- {action.get('title', '')}：{details}")

    rl = data.get("reading_list", [])
    if rl:
        parts.append("\n【已在书单上的书】（避免重复推荐）")
        parts.append("；".join(b.get("title", "") for b in rl[:15]))

    refs = data.get("reflections", [])
    if refs:
        parts.append(f"\n【上次反思】{refs[-1].get('date','')}")

    return "\n".join(parts).strip()


def reflection_readiness(data: dict, max_cards: int = 30) -> dict:
    """Return a traceable snapshot for deciding whether another reflection is useful.

    The signature only covers records actually used as reflection evidence. Generated
    books and previous reflections are intentionally excluded, otherwise a reflection
    would make its own source signature stale immediately.
    """
    cards = (data.get("cards", []) or [])[-max_cards:]
    open_gaps = [
        gap for gap in data.get("gaps", [])
        if gap.get("status") != "resolved"
    ][:12]
    active_actions = [
        action for action in data.get("actions", [])
        if action.get("status") == "active"
    ][:8]
    completed_actions = [
        action for action in data.get("actions", [])
        if action.get("status") == "done" and action.get("evidence")
    ][-10:]
    thinking = data.get("thinking_style", {}) or {}

    source_stats = {
        "cards": len(cards),
        "evidence": sum(len(action.get("evidence", [])) for action in completed_actions),
        "gaps": len(open_gaps),
        "actions": len(active_actions),
    }
    signature_payload = {
        "thinking_style": {
            key: thinking.get(key, [])
            for key in ("patterns", "strengths", "blindspots", "growth")
        },
        "cards": [
            {
                key: card.get(key)
                for key in ("id", "date", "title", "topics", "core", "why", "extend")
            }
            for card in cards
        ],
        "open_gaps": [
            {
                key: gap.get(key)
                for key in ("id", "text", "direction", "status", "source")
            }
            for gap in open_gaps
        ],
        "active_actions": [
            {
                key: action.get(key)
                for key in ("id", "title", "first_step", "done_when", "due_date", "status")
            }
            for action in active_actions
        ],
        "completed_actions": [
            {
                "id": action.get("id"),
                "title": action.get("title"),
                "completed_at": action.get("completed_at"),
                "evidence": [
                    {
                        key: item.get(key)
                        for key in ("id", "date", "text", "learning")
                    }
                    for item in action.get("evidence", [])[-3:]
                ],
            }
            for action in completed_actions
        ],
    }
    signature = hashlib.sha256(
        json.dumps(
            signature_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()[:20]

    refs = data.get("reflections", []) or []
    latest = refs[-1] if refs else {}
    last_date = latest.get("date", "")
    days_since_last = None
    if last_date:
        try:
            days_since_last = max(0, (date.today() - date.fromisoformat(last_date)).days)
        except (TypeError, ValueError):
            pass

    has_content = bool(
        sum(source_stats.values())
        or any(thinking.get(key) for key in ("patterns", "strengths", "blindspots", "growth"))
    )
    unchanged = bool(latest.get("source_signature") == signature)
    signal_total = sum(source_stats.values())

    if not has_content:
        state = "empty"
        title = "先积累几条真实记录"
        description = "先去对话并完成一次沉淀；只有聊天记录还不会成为反思依据。"
    elif unchanged:
        state = "unchanged"
        title = "上次反思后还没有新变化"
        description = "不用重复生成。先推进一个行动、补一条证据，或沉淀新的认知。"
    elif not refs:
        state = "ready" if signal_total >= 3 else "gathering"
        title = "已经可以做第一次反思" if state == "ready" else "可以先试一次，也可以再积累"
        description = (
            "这些记录足以形成一次有依据的回顾。"
            if state == "ready"
            else "当前素材还不多，继续沉淀几条后，反思会更具体。"
        )
    elif days_since_last is not None and days_since_last >= 7:
        state = "ready"
        title = "现在值得再回顾一次"
        description = f"距上次反思 {days_since_last} 天，知识库也已有新的变化。"
    else:
        state = "gathering"
        title = "新的变化正在积累"
        elapsed = f"距上次反思 {days_since_last} 天。" if days_since_last is not None else ""
        description = elapsed + "现在也能生成，但等到一周左右通常更容易看出变化。"

    return {
        "state": state,
        "title": title,
        "description": description,
        "can_generate": has_content,
        "recommended": state == "ready",
        "unchanged": unchanged,
        "last_date": last_date,
        "days_since_last": days_since_last,
        "source_signature": signature,
        "source_stats": source_stats,
    }


def record_response_feedback(payload: dict) -> dict:
    """保存带场景的正负示例；三次相似负反馈后只提出规则候选。"""
    with _lock:
        data = load_data()
        result = conversation_memory.record_feedback(data, payload)
        save_data(data)
    return result


def get_conversation_memory() -> dict:
    return conversation_memory.public_view(load_data())


def update_conversation_memory(payload: dict) -> dict:
    with _lock:
        data = load_data()
        result = conversation_memory.apply_operation(data, payload)
        save_data(data)
    return result


def build_portrait_block(data: dict) -> str:
    """完整列出当前四类认知肖像，供沉淀时让模型在其上修订（而非截断版）。"""
    ts = data.get("thinking_style", {})
    corrections = _portrait_corrections(data)
    corrected_ids = {item["id"] for item in corrections}
    labels = [
        ("patterns", "惯用思维模式"),
        ("strengths", "认知优势"),
        ("blindspots", "可能的盲区/倾向"),
        ("growth", "成长轨迹"),
    ]
    lines = []
    for key, name in labels:
        items = [
            text for text in (
                (item or "").strip()
                for item in ts.get(key, []) or []
            )
            if text and _portrait_observation_id(key, text) not in corrected_ids
        ]
        lines.append(f"【{name}】当前 {len(items)} 条：")
        lines += [f"- {x}" for x in items] if items else ["-（暂无）"]
    if corrections:
        lines.append("【用户修正（优先级最高）】")
        lines.append("下列原观察已被用户明确修正。下一版肖像必须删除或依据用户说明重写，不得原样保留：")
        for item in corrections:
            lines.append(f"- 原观察：{item['original']}")
            lines.append(f"  用户说明：{item['note']}")
    return "\n".join(lines).strip()


# ---------------------------------------------------------------------------
# 合并沉淀结果
# ---------------------------------------------------------------------------
def apply_distill(result: dict) -> dict:
    """把 DeepSeek 抽取的沉淀结果合并进 data.json，返回简报。"""
    with _lock:
        data = load_data()
        d = today()
        report = {
            "cards": 0, "actions": 0, "gaps": 0, "vocab": 0, "resolved": 0,
            "thinking_updated": False, "portrait_updated": False,
            "created_ids": {"cards": [], "actions": [], "gaps": []},
        }

        existing_titles = {c.get("title", "").strip() for c in data["cards"]}
        for c in result.get("cards", []):
            title = (c.get("title") or "").strip()
            if not title or title in existing_titles:
                continue
            card_id = _new_id("card")
            data["cards"].append({
                "id": card_id,
                "date": d,
                "title": title,
                "topics": c.get("topics", []),
                "english": c.get("english", {}),
                "core": c.get("core", ""),
                "why": c.get("why", ""),
                "extend": c.get("extend", ""),
            })
            existing_titles.add(title)
            report["cards"] += 1
            report["created_ids"]["cards"].append(card_id)

        existing_action_titles = {
            a.get("title", "").strip() for a in data["actions"] if a.get("status") == "active"
        }
        for a in result.get("actions", [])[:3]:
            title = (a.get("title") or "").strip()[:120]
            if not title or title in existing_action_titles:
                continue
            action_id = _new_id("action")
            data["actions"].append({
                "id": action_id,
                "title": title,
                "type": (a.get("type") or "other").strip()[:30],
                "why": (a.get("why") or "").strip()[:500],
                "first_step": (a.get("first_step") or "").strip()[:500],
                "done_when": (a.get("done_when") or "").strip()[:500],
                "due_date": "",
                "status": "active",
                "source_type": "distill",
                "source_id": "",
                "created_at": d,
                "completed_at": "",
                "evidence": [],
            })
            existing_action_titles.add(title)
            report["actions"] += 1
            report["created_ids"]["actions"].append(action_id)

        ts_in = result.get("thinking_style_updates", {})
        ts = data["thinking_style"]
        keys = ("patterns", "strengths", "blindspots", "growth")

        def _clean(key):
            seen, out = set(), []
            for item in ts_in.get(key, []):
                item = (item or "").strip()
                if item and item not in seen:
                    seen.add(item)
                    out.append(item)
            return out

        cleaned = {k: _clean(k) for k in keys}
        # 全量重写：模型给了修订后的完整肖像 → 整组替换（合并/修正/删旧）。
        # 保护：必须至少有一类非空，避免解析失败时把整张画像清空。
        if result.get("portrait_revised") and any(cleaned.values()):
            for key in keys:
                if cleaned[key] != ts.get(key, []):
                    report["thinking_updated"] = True
                ts[key] = cleaned[key]
        else:
            # 回退（解析失败/模型没重写）：仍按旧逻辑追加，绝不丢历史。
            for key in keys:
                for item in cleaned[key]:
                    if item not in ts[key]:
                        ts[key].append(item)
                        report["thinking_updated"] = True
        if report["thinking_updated"]:
            ts["updated"] = d

        existing_gaps = {g.get("text", "").strip() for g in data["gaps"]}
        for g in result.get("gaps", []):
            text = (g.get("text") or "").strip()
            if not text or text in existing_gaps:
                continue
            gap_id = _new_id("gap")
            data["gaps"].append({
                "id": gap_id,
                "text": text,
                "direction": g.get("direction", ""),
                "status": "open",
                "source": d,
            })
            existing_gaps.add(text)
            report["gaps"] += 1
            report["created_ids"]["gaps"].append(gap_id)

        for key in result.get("resolved_gaps", []):
            key = (key or "").strip()
            if not key:
                continue
            for g in data["gaps"]:
                if g.get("status") != "resolved" and key in g.get("text", ""):
                    g["status"] = "resolved"
                    g["resolved_at"] = d
                    report["resolved"] += 1

        existing_terms = {v.get("term", "").strip().lower() for v in data["english_vocab"]}
        for v in result.get("english_vocab", []):
            term = (v.get("term") or "").strip()
            if not term or term.lower() in existing_terms:
                continue
            data["english_vocab"].append({
                "term": term,
                "def": v.get("def", ""),
                "example": v.get("example", ""),
                "first_seen": d,
            })
            existing_terms.add(term.lower())
            report["vocab"] += 1

        data["meta"]["last_distill"] = d
        save_data(data)
        regenerate_markdown(data)
        report["note"] = result.get("note", "")
        report["summary"] = result.get("summary", "")
        return report


# ---------------------------------------------------------------------------
# 合并反思结果
# ---------------------------------------------------------------------------
def set_gap_status(gap_id: str, status: str) -> bool:
    """把某个缺口标记为 resolved / open。"""
    with _lock:
        data = load_data()
        hit = False
        for g in data["gaps"]:
            if g.get("id") == gap_id:
                g["status"] = status
                if status == "resolved":
                    g["resolved_at"] = today()
                else:
                    g.pop("resolved_at", None)
                hit = True
                break
        if hit:
            save_data(data)
            regenerate_markdown(data)
        return hit


def _valid_due_date(value: str) -> str:
    value = (value or "").strip()
    if not value:
        return ""
    try:
        date.fromisoformat(value)
    except ValueError:
        return ""
    return value


def create_action(payload: dict) -> dict:
    """创建一个用户行动。模型建议和缺口转换走各自入口，避免伪造来源。"""
    title = (payload.get("title") or "").strip()[:120]
    if not title:
        return {"ok": False, "error": "行动标题不能为空。"}
    with _lock:
        data = load_data()
        action = {
            "id": _new_id("action"),
            "title": title,
            "type": (payload.get("type") or "other").strip()[:30],
            "why": (payload.get("why") or "").strip()[:500],
            "first_step": (payload.get("first_step") or "").strip()[:500],
            "done_when": (payload.get("done_when") or "").strip()[:500],
            "due_date": _valid_due_date(payload.get("due_date", "")),
            "status": "active",
            "source_type": "manual",
            "source_id": "",
            "created_at": today(),
            "completed_at": "",
            "evidence": [],
        }
        data["actions"].append(action)
        save_data(data)
        regenerate_markdown(data)
        return {"ok": True, "action": action}


def convert_gap_to_action(gap_id: str) -> dict:
    """把知识缺口变成行动，但不自动把缺口标记为已解决。"""
    with _lock:
        data = load_data()
        gap = next((g for g in data["gaps"] if g.get("id") == gap_id), None)
        if not gap:
            return {"ok": False, "error": "找不到这个缺口。"}
        existing = next(
            (a for a in data["actions"] if a.get("source_type") == "gap" and a.get("source_id") == gap_id and a.get("status") != "archived"),
            None,
        )
        if existing:
            return {"ok": True, "action": existing, "existing": True}
        action = {
            "id": _new_id("action"),
            "title": (gap.get("text") or "补上这个知识缺口").strip()[:120],
            "type": "learning",
            "why": (gap.get("text") or "").strip()[:500],
            "first_step": (gap.get("direction") or "先写下一个可以验证的问题").strip()[:500],
            "done_when": "写下实际验证结果，并判断这个缺口是否已经解决",
            "due_date": "",
            "status": "active",
            "source_type": "gap",
            "source_id": gap_id,
            "created_at": today(),
            "completed_at": "",
            "evidence": [],
        }
        data["actions"].append(action)
        gap["action_id"] = action["id"]
        save_data(data)
        regenerate_markdown(data)
        return {"ok": True, "action": action, "existing": False}


def convert_card_to_action(card_id: str) -> dict:
    """Turn an insight into a traceable action without inventing completion evidence."""
    with _lock:
        data = load_data()
        card = next((c for c in data["cards"] if c.get("id") == card_id), None)
        if not card:
            return {"ok": False, "error": "找不到这张认知卡片。"}
        existing = next(
            (a for a in data["actions"] if a.get("source_type") == "card" and a.get("source_id") == card_id and a.get("status") != "archived"),
            None,
        )
        if existing:
            return {"ok": True, "action": existing, "existing": True}
        title = (card.get("title") or "验证这条认知").strip()[:120]
        action = {
            "id": _new_id("action"),
            "title": f"验证：{title}"[:120],
            "type": "learning",
            "why": (card.get("core") or card.get("why") or "").strip()[:500],
            "first_step": (card.get("extend") or "写下一个十分钟内可以开始的验证步骤").strip()[:500],
            "done_when": "记录实际做法和结果，并判断这条认知是否仍然成立",
            "due_date": "",
            "status": "active",
            "source_type": "card",
            "source_id": card_id,
            "created_at": today(),
            "completed_at": "",
            "evidence": [],
        }
        data["actions"].append(action)
        card["action_id"] = action["id"]
        save_data(data)
        regenerate_markdown(data)
        return {"ok": True, "action": action, "existing": False}


def update_action(payload: dict) -> dict:
    action_id = (payload.get("id") or "").strip()
    operation = (payload.get("operation") or "").strip()
    if not action_id:
        return {"ok": False, "error": "缺少行动 ID。"}
    with _lock:
        data = load_data()
        action = next((a for a in data["actions"] if a.get("id") == action_id), None)
        if not action:
            return {"ok": False, "error": "找不到这个行动。"}
        if operation == "complete":
            evidence = (payload.get("evidence") or "").strip()[:1000]
            learning = (payload.get("learning") or "").strip()[:1000]
            if not evidence:
                return {"ok": False, "error": "请先写下你实际做了什么。"}
            evidence_item = {
                "id": _new_id("evidence"), "date": today(), "text": evidence,
            }
            if learning:
                evidence_item["learning"] = learning
            action.setdefault("evidence", []).append(evidence_item)
            action["status"] = "done"
            action["completed_at"] = today()
            source_gap_resolved = False
            if payload.get("resolve_source_gap") and action.get("source_type") == "gap":
                source_gap = next(
                    (g for g in data["gaps"] if g.get("id") == action.get("source_id")),
                    None,
                )
                if source_gap and source_gap.get("status") != "resolved":
                    source_gap["status"] = "resolved"
                    source_gap["resolved_at"] = today()
                    source_gap_resolved = True
        elif operation == "reopen":
            action["status"] = "active"
            action["completed_at"] = ""
        elif operation == "archive":
            action["status"] = "archived"
        else:
            return {"ok": False, "error": "不支持的行动操作。"}
        save_data(data)
        regenerate_markdown(data)
        return {
            "ok": True,
            "action": action,
            "source_gap_resolved": source_gap_resolved if operation == "complete" else False,
        }


def get_retrieval_enabled() -> bool:
    data = load_data()
    return data.get("retrieval_enabled", True)


def set_retrieval_enabled(enabled: bool) -> bool:
    with _lock:
        data = load_data()
        data["retrieval_enabled"] = bool(enabled)
        save_data(data)
    retrieval.invalidate_cache(auth.current_user_id())
    return True


def set_book_status(title: str, status: str) -> bool:
    """把书单里某本书标记为 读完 / 想读（按标题匹配，标题在书单里唯一）。"""
    with _lock:
        data = load_data()
        hit = False
        for b in data["reading_list"]:
            if b.get("title", "").strip() == title.strip():
                b["status"] = status
                if status == "读完":
                    b["finished_at"] = today()
                else:
                    b.pop("finished_at", None)
                hit = True
                break
        if hit:
            save_data(data)
            regenerate_markdown(data)
        return hit


def apply_reflect(result: dict, source_snapshot: dict | None = None) -> dict:
    with _lock:
        data = load_data()
        d = today()
        text = reflect_to_text(result, d)
        _merge_books_from_result(data, result)

        record = {"date": d, "data": result, "text": text}
        if source_snapshot:
            record["source_signature"] = source_snapshot.get("source_signature", "")
            record["source_stats"] = dict(source_snapshot.get("source_stats", {}))
        data["reflections"].append(record)
        data["meta"]["last_reflect"] = d
        save_data(data)
        regenerate_markdown(data)
        return record


def reflect_to_text(result: dict, d: str) -> str:
    """把反思结构转成清爽的纯文本（飞书不渲染 Markdown，所以不用 # 标题）。"""
    L = [f"🌟 成长反思 · {d}", ""]
    if result.get("thinking_now"):
        L.append("🪞 这阶段你在想什么")
        L += [f"· {x}" for x in result["thinking_now"]]
        L.append("")
    if result.get("growth_seen"):
        L.append("🌱 我看见的成长")
        L += [f"· {x}" for x in result["growth_seen"]]
        L.append("")
    if result.get("directions"):
        L.append("🧭 建议深挖的方向")
        for x in result["directions"]:
            L.append(f"· {x.get('title','')}")
            if x.get("why_now"):
                L.append(f"  为什么现在：{x['why_now']}")
            if x.get("first_step"):
                L.append(f"  第一步：{x['first_step']}")
        L.append("")
    if result.get("gaps_to_fill"):
        L.append("🔍 该补的缺口")
        for x in result["gaps_to_fill"]:
            L.append(f"· {x.get('gap','')} → {x.get('how','')}")
        L.append("")
    if result.get("books"):
        L.append("📚 为你挑的书")
        for b in result["books"]:
            L.append(f"· 《{b.get('title','')}》{b.get('title_en','') and '（'+b['title_en']+'）'} {b.get('author','')} [{b.get('priority','')}]")
            if b.get("why"):
                L.append(f"  {b['why']}")
            if b.get("gain"):
                L.append(f"  收获：{b['gain']}")
        L.append("")
    if result.get("english_today"):
        L.append("🔤 今日英文")
        for v in result["english_today"]:
            ex = f" — {v['example']}" if v.get("example") else ""
            L.append(f"· {v.get('term','')}：{v.get('def','')}{ex}")
        L.append("")
    if result.get("friend_words"):
        L.append("💛 " + result["friend_words"])
    return "\n".join(L).strip()


# ---------------------------------------------------------------------------
# 每周回顾
# ---------------------------------------------------------------------------
def review_readiness(data: dict) -> dict:
    """判断是否值得生成本周回顾。基于本周新增素材的签名防重复。"""
    today = date.today()
    week_start = (today - timedelta(days=today.weekday())).isoformat()
    week_end = (today + timedelta(days=6 - today.weekday())).isoformat()

    new_cards = [c for c in data.get("cards", []) if c.get("date", "") >= week_start]
    completed_actions = [
        a for a in data.get("actions", [])
        if a.get("status") == "done" and (a.get("completed_at", "") or a.get("created_at", "")) >= week_start
    ]
    resolved_gaps = [
        g for g in data.get("gaps", [])
        if g.get("status") == "resolved" and (g.get("resolved_at", "") or "") >= week_start
    ]
    evidence_added = [
        e for a in data.get("actions", [])
        for e in a.get("evidence", [])
        if isinstance(e, dict) and (e.get("date", "") or "") >= week_start
    ]
    thinking = data.get("thinking_style", {}) or {}
    portrait_updated = thinking.get("updated", "") >= week_start

    source_stats = {
        "new_cards": len(new_cards),
        "completed_actions": len(completed_actions),
        "resolved_gaps": len(resolved_gaps),
        "evidence_added": len(evidence_added),
        "portrait_updated": portrait_updated,
    }

    signature_payload = {
        "week": week_start,
        "new_cards": [{"id": c.get("id", "")} for c in new_cards],
        "completed_actions": [{"id": a.get("id", "")} for a in completed_actions],
        "resolved_gaps": [{"id": g.get("id", "")} for g in resolved_gaps],
        "evidence_added": [{"id": e.get("id", "")} for e in evidence_added],
        "portrait_updated": portrait_updated,
        "thinking_style": {k: thinking.get(k, []) for k in ("patterns", "strengths", "blindspots", "growth")},
    }
    signature = hashlib.sha256(
        json.dumps(signature_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:20]

    existing_reviews = data.get("reviews", []) or []
    this_week_review = next((r for r in existing_reviews if r.get("week", "").startswith(week_start[:7])), None)

    days_since_last = None
    last_review = existing_reviews[-1] if existing_reviews else None
    if last_review:
        try:
            days_since_last = max(0, (today - date.fromisoformat(last_review.get("week", "")[:10])).days)
        except (ValueError, TypeError):
            pass

    has_content = bool(sum(v for v in source_stats.values() if isinstance(v, int)))
    unchanged = bool(this_week_review and this_week_review.get("source_signature") == signature)
    signal_total = sum(v for v in source_stats.values() if isinstance(v, int)) + (1 if portrait_updated else 0)

    if not has_content:
        state = "empty"
        title = "这周还没有新记录"
        description = "先完成几次对话沉淀、推进一个行动，周回顾才有素材。"
    elif unchanged:
        state = "unchanged"
        title = "本周回顾已生成，暂无新变化"
        description = "同周内不用重复生成。继续推进行动或沉淀新认知后再回来。"
    elif this_week_review:
        state = "regenerable"
        title = "本周已有回顾，但有新变化"
        description = "可以重新生成，覆盖本周旧版回顾。"
    elif not existing_reviews:
        state = "ready" if signal_total >= 2 else "gathering"
        title = "可以生成第一次周回顾" if state == "ready" else "可以先试一次"
        description = (
            "这周的变化足够形成一次回顾。"
            if state == "ready"
            else "素材还不多，也可以先试一次。"
        )
    elif days_since_last is not None and days_since_last >= 5:
        state = "ready"
        title = "现在值得生成新一周回顾"
        description = f"距上次回顾 {days_since_last} 天，这周也有新的变化。"
    else:
        state = "gathering"
        title = "新的变化正在积累"
        description = f"距上次回顾 {days_since_last or 0} 天。再等几天通常更容易看出变化。"

    return {
        "state": state,
        "title": title,
        "description": description,
        "week": week_start,
        "can_generate": has_content or bool(existing_reviews),
        "recommended": state in ("ready", "regenerable"),
        "unchanged": unchanged,
        "last_week": last_review.get("week", "") if last_review else None,
        "days_since_last": days_since_last,
        "source_signature": signature,
        "source_stats": source_stats,
    }


def _merge_books_from_result(data: dict, result: dict) -> int:
    """从反思/回顾结果中提取推荐书单，去重后合并进 data。返回新增数量。"""
    existing_books = {b.get("title", "").strip() for b in data.get("reading_list", [])}
    added = 0
    for b in result.get("books", []):
        title = (b.get("title") or "").strip()
        if not title or title in existing_books:
            continue
        data["reading_list"].append({
            "title": title,
            "title_en": b.get("title_en", ""),
            "author": b.get("author", ""),
            "priority": b.get("priority", "中"),
            "why": b.get("why", ""),
            "gain": b.get("gain", ""),
            "status": "想读",
            "added": today(),
        })
        existing_books.add(title)
        added += 1
    return added


def apply_review(result: dict, source_snapshot: dict | None = None) -> dict:
    with _lock:
        data = load_data()
        d = today()
        readiness = source_snapshot or review_readiness(data)
        week_start = readiness.get("week", d)
        text = review_to_text(result, week_start)
        added_books = _merge_books_from_result(data, result)

        record = {
            "id": _new_id("review"),
            "week": week_start,
            "generated_at": d,
            "data": result,
            "text": text,
            "book_count": added_books,
        }
        if source_snapshot:
            record["source_signature"] = source_snapshot.get("source_signature", "")
            record["source_stats"] = dict(source_snapshot.get("source_stats", {}))
        reviews = data.get("reviews", [])
        existing_idx = next(
            (i for i, r in enumerate(reviews) if r.get("week", "") == week_start),
            None,
        )
        if existing_idx is not None:
            reviews[existing_idx] = record
        else:
            reviews.append(record)
        data["reviews"] = reviews
        data["meta"]["last_reflect"] = d
        save_data(data)
        regenerate_markdown(data)
        return record


def review_to_text(result: dict, week: str) -> str:
    L = [f"📅 周回顾 · {week}", ""]
    if result.get("growth_seen"):
        L.append("🌱 这周的变化")
        L += [f"· {x}" for x in result["growth_seen"]]
        L.append("")
    if result.get("stuck_patterns"):
        L.append("🔄 还在反复的模式")
        L += [f"· {x}" for x in result["stuck_patterns"]]
        L.append("")
    if result.get("old_new"):
        L.append("🪞 旧我 vs 这周的我")
        L += [f"· {x}" for x in result["old_new"]]
        L.append("")
    if result.get("focus"):
        L.append("🎯 下周重点")
        for x in result["focus"]:
            L.append(f"· {x.get('title', '')}")
            if x.get("why"):
                L.append(f"  为什么：{x['why']}")
            if x.get("first_step"):
                L.append(f"  第一步：{x['first_step']}")
        L.append("")
    if result.get("books"):
        L.append("📚 推荐书单")
        for b in result["books"]:
            L.append(f"· 《{b.get('title', '')}》{b.get('title_en', '') and '（' + b['title_en'] + '）'} {b.get('author', '')} [{b.get('priority', '')}]")
        L.append("")
    if result.get("english_today"):
        L.append("🔤 英文")
        for v in result["english_today"]:
            ex = f" — {v['example']}" if v.get("example") else ""
            L.append(f"· {v.get('term', '')}：{v.get('def', '')}{ex}")
        L.append("")
    if result.get("friend_words"):
        L.append("💛 " + result["friend_words"])
    return "\n".join(L).strip()


# ---------------------------------------------------------------------------
# 生成人类可读的 Markdown 导出
# ---------------------------------------------------------------------------
def regenerate_markdown(data: dict) -> None:
    _write_cards_md(data)
    _write_actions_md(data)
    _write_thinking_md(data)
    _write_gaps_md(data)
    _write_books_md(data)
    _write_vocab_md(data)
    _write_index_md(data)
    refs = data.get("reflections", [])
    if refs:
        last = refs[-1]
        root = _user_root()
        (root / "reflections").mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            root / "reflections" / f"{last['date']}.md",
            "# 成长反思 · " + last["date"] + "\n\n" + last.get("text", ""),
        )
    reviews = data.get("reviews", [])
    if reviews:
        last = reviews[-1]
        root = _user_root()
        (root / "reviews").mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            root / "reviews" / f"{last['week']}.md",
            "# 周回顾 · " + last["week"] + "\n\n" + last.get("text", ""),
        )


def _write_cards_md(data: dict) -> None:
    root = _user_root()
    (root / "cards").mkdir(parents=True, exist_ok=True)
    by_date = {}
    for c in data["cards"]:
        by_date.setdefault(c.get("date", "undated"), []).append(c)
    for d, cards in by_date.items():
        lines = []
        for c in cards:
            eng = c.get("english", {}) or {}
            lines.append(f"## {c.get('title','')} · {d}\n")
            lines.append(f"**主题**：{' '.join(c.get('topics', []))}")
            if eng.get("term"):
                lines.append(f"**英文术语**：{eng.get('term','')} ({eng.get('def','')})")
            lines.append(f"\n**核心**：{c.get('core','')}\n")
            lines.append(f"**为什么重要 / 触发场景**：{c.get('why','')}\n")
            if c.get("extend"):
                lines.append(f"**延伸**：{c.get('extend','')}\n")
            lines.append("")
        atomic_write_text(root / "cards" / f"{d}.md", "\n".join(lines))


def _write_actions_md(data: dict) -> None:
    root = _user_root()
    (root / "actions").mkdir(parents=True, exist_ok=True)
    active = [a for a in data.get("actions", []) if a.get("status") == "active"]
    done = [a for a in data.get("actions", []) if a.get("status") == "done"]
    lines = ["# 下一步与行动证据", "", "## 正在推进", ""]
    if active:
        for a in active:
            due = f" · 截止：{a.get('due_date')}" if a.get("due_date") else ""
            lines.append(f"- [ ] {a.get('title', '')}{due}")
            if a.get("first_step"):
                lines.append(f"  - 第一步：{a['first_step']}")
            if a.get("done_when"):
                lines.append(f"  - 完成标准：{a['done_when']}")
    else:
        lines.append("（暂无）")
    lines += ["", "## 已完成", ""]
    if done:
        for a in done:
            lines.append(f"- [x] {a.get('title', '')} · 完成于：{a.get('completed_at', '')}")
            for e in a.get("evidence", []):
                lines.append(f"  - 证据 {e.get('date', '')}：{e.get('text', '')}")
                if e.get("learning"):
                    lines.append(f"    - 新认识：{e.get('learning', '')}")
    else:
        lines.append("（暂无）")
    atomic_write_text(root / "actions" / "next-actions.md", "\n".join(lines))


def _write_thinking_md(data: dict) -> None:
    root = _user_root()
    ts = data["thinking_style"]
    (root / "thinking-style").mkdir(parents=True, exist_ok=True)
    L = ["# 思考模式画像", "", f"最近更新：{ts.get('updated','（暂无）')}", ""]
    L += ["## 🧠 惯用思维模式", ""] + ([f"- {x}" for x in ts["patterns"]] or ["（待观察）"]) + [""]
    L += ["## 💪 认知优势", ""] + ([f"- {x}" for x in ts["strengths"]] or ["（待观察）"]) + [""]
    L += ["## ⚠️ 可能的盲区 / 倾向", ""] + ([f"- {x}" for x in ts["blindspots"]] or ["（待观察）"]) + [""]
    L += ["## 🔄 成长轨迹", ""] + ([f"- {x}" for x in ts["growth"]] or ["（待观察）"]) + [""]
    atomic_write_text(root / "thinking-style" / "profile.md", "\n".join(L))


def _write_gaps_md(data: dict) -> None:
    root = _user_root()
    (root / "gaps").mkdir(parents=True, exist_ok=True)
    open_g = [g for g in data["gaps"] if g.get("status") != "resolved"]
    done_g = [g for g in data["gaps"] if g.get("status") == "resolved"]
    L = ["# 知识缺口与待解决的问题", "", "## 🔓 待解决", ""]
    L += ([f"- [ ] {g['text']} · 来源：{g.get('source','')} · 建议方向：{g.get('direction','')}" for g in open_g] or ["（暂无）"])
    L += ["", "## ✅ 已解决归档", ""]
    L += ([f"- [x] {g['text']} · 解决于：{g.get('resolved_at','')}" for g in done_g] or ["（暂无）"])
    atomic_write_text(root / "gaps" / "open-questions.md", "\n".join(L))


def _write_books_md(data: dict) -> None:
    root = _user_root()
    (root / "reading-list").mkdir(parents=True, exist_ok=True)
    L = ["# 推荐书单", ""]
    order = {"高": 0, "中": 1, "低": 2}
    for b in sorted(data["reading_list"], key=lambda x: order.get(x.get("priority", "中"), 1)):
        L.append(f"### 《{b.get('title','')}》{('（'+b['title_en']+'）') if b.get('title_en') else ''} {b.get('author','')}")
        L.append(f"- **优先级**：{b.get('priority','')}　**状态**：{b.get('status','')}")
        if b.get("why"):
            L.append(f"- **为什么是你现在该读的**：{b['why']}")
        if b.get("gain"):
            L.append(f"- **读它能得到什么**：{b['gain']}")
        L.append("")
    if not data["reading_list"]:
        L.append("（第一次反思后生成）")
    atomic_write_text(root / "reading-list" / "books.md", "\n".join(L))


def _write_vocab_md(data: dict) -> None:
    root = _user_root()
    (root / "english").mkdir(parents=True, exist_ok=True)
    L = ["# 英文术语累积", "", "| 英文 | 释义 | 例句 / 语境 | 首次出现 |", "|------|------|------------|----------|"]
    for v in data["english_vocab"]:
        L.append(f"| {v.get('term','')} | {v.get('def','')} | {v.get('example','')} | {v.get('first_seen','')} |")
    if not data["english_vocab"]:
        L.append("| (暂无) | | | |")
    atomic_write_text(root / "english" / "vocab.md", "\n".join(L))


def _write_index_md(data: dict) -> None:
    root = _user_root()
    meta = data["meta"]
    open_gaps = sum(1 for g in data["gaps"] if g.get("status") != "resolved")
    active_actions = sum(1 for a in data.get("actions", []) if a.get("status") == "active")
    to_read = sum(1 for b in data["reading_list"] if b.get("status") != "读完")
    L = [
        "# 个人知识体系 · 总索引", "",
        f"- 认知卡片总数：{len(data['cards'])}",
        f"- 正在推进的行动：{active_actions}",
        f"- 待解决知识缺口：{open_gaps}",
        f"- 书单待读：{to_read}",
        f"- 英文术语：{len(data['english_vocab'])}",
        f"- 最近一次沉淀：{meta.get('last_distill') or '（暂无）'}",
        f"- 最近一次反思：{meta.get('last_reflect') or '（暂无）'}",
        "", "> 由本地 Web 应用（DeepSeek 驱动）自动维护。打开 webapp 即可对话、沉淀、反思、浏览可视化知识库。",
    ]
    atomic_write_text(root / "INDEX.md", "\n".join(L))


# ---------------------------------------------------------------------------
# 前端可视化数据 + 统计
# ---------------------------------------------------------------------------
def get_knowledge(light: bool = False) -> dict:
    data = load_data()
    topics = {}
    for c in data["cards"]:
        for t in c.get("topics", []):
            topics.setdefault(t, []).append(c["id"])
    data["_topics"] = [{"name": k, "count": len(v), "card_ids": v} for k, v in sorted(topics.items(), key=lambda x: -len(x[1]))]
    data["_stats"] = {
        "cards": len(data["cards"]),
        "active_actions": sum(1 for a in data.get("actions", []) if a.get("status") == "active"),
        "done_actions": sum(1 for a in data.get("actions", []) if a.get("status") == "done"),
        "open_gaps": sum(1 for g in data["gaps"] if g.get("status") != "resolved"),
        "resolved_gaps": sum(1 for g in data["gaps"] if g.get("status") == "resolved"),
        "books": len(data["reading_list"]),
        "vocab": len(data["english_vocab"]),
        "reflections": len(data["reflections"]),
        "reviews": len(data.get("reviews", [])),
        "topics": len(topics),
    }
    by_day = {}
    for c in data["cards"]:
        by_day[c.get("date", "")] = by_day.get(c.get("date", ""), 0) + 1
    cum, total = [], 0
    for day in sorted(by_day):
        total += by_day[day]
        cum.append({"date": day, "cards": by_day[day], "total": total})
    data["_growth"] = cum
    data["_reflection_readiness"] = reflection_readiness(data)
    data["_review_readiness"] = review_readiness(data)
    data["_portrait"] = compute_portrait(data)
    data["_network"] = knowledge_network.build_network(data)
    if light:
        data["cards"] = data["cards"][-15:]
        data["actions"] = [a for a in data["actions"] if a.get("status") == "active"][-10:]
        data["gaps"] = [g for g in data["gaps"] if g.get("status") != "resolved"][-10:]
        data["reflections"] = data["reflections"][-2:]
        data["reviews"] = data.get("reviews", [])[-2:]
        for a in data["actions"]:
            a["evidence"] = a.get("evidence", [])[-3:]
    return data


# ---------------------------------------------------------------------------
# 认知肖像：从既有数据派生多维可视化指标
# ---------------------------------------------------------------------------
# 思维模式分桶：把卡片主题映射成「认知模式」。每个主题归入第一个命中的桶，
# 桶的权重 = 命中主题的卡片频次之和。这样饼图里的「模式分布」全部源自真实主题数据。
MODE_BUCKETS = [
    ("自我审判倾向", ["自我审判", "自我惩罚", "自责", "自我价值", "muhasabah"]),
    ("反思内省型", ["自我认知", "反思", "觉察", "觉知", "内在", "元认知", "正念", "内省", "认知偏差"]),
    ("关系情感型", ["亲密", "情感", "情绪", "冲突", "沟通", "同理", "边界", "爱", "关系", "信任", "陪伴"]),
    ("理性分析型", ["系统思维", "证据", "结构", "逻辑", "分析", "决策", "认知差异", "时间观", "系统"]),
    ("实用导向倾向", ["产品", "工程", "执行", "行动", "技能", "创业", "时间管理", "学业", "个人品牌"]),
    ("焦虑调节型", ["焦虑", "心理健康", "心理韧性", "情绪调节", "韧性", "压力"]),
    ("感官体验型", ["当下", "体验", "神圣", "日常", "偶然", "意义", "审美", "分心"]),
    ("探索好奇型", ["学习", "阅读", "跨界", "好奇", "探索", "信仰", "宗教", "成长", "习惯"]),
]


def _bucket_of_topic(name: str) -> str:
    n = name.lstrip("#").strip()
    for mode, kws in MODE_BUCKETS:
        for kw in kws:
            if kw in n:
                return mode
    return "其他"


_PORTRAIT_STOP_TERMS = {
    "一个", "一种", "这个", "自己", "不是", "可以", "需要", "没有", "已经",
    "正在", "可能", "时候", "对于", "通过", "更加", "仍然", "容易", "能够",
    "用户", "他的", "他们", "我们", "什么", "如何", "因为", "所以",
}


def _portrait_terms(text: str) -> set[str]:
    """Create conservative lexical terms for linking an observation to saved records."""
    clean = "".join(ch.lower() if ch.isalnum() else " " for ch in str(text or ""))
    terms = {
        word for word in clean.split()
        if len(word) >= 3 and not word.isdigit()
    }
    for chunk in clean.split():
        if not any("\u4e00" <= ch <= "\u9fff" for ch in chunk):
            continue
        terms.update(
            chunk[index:index + 2]
            for index in range(max(0, len(chunk) - 1))
            if chunk[index:index + 2] not in _PORTRAIT_STOP_TERMS
        )
    return terms


def _portrait_candidates(data: dict) -> list[dict]:
    candidates = []
    for card in data.get("cards", []) or []:
        body = " ".join([
            card.get("title", ""),
            card.get("core", ""),
            card.get("why", ""),
            card.get("extend", ""),
            " ".join(card.get("topics", []) or []),
        ])
        candidates.append({
            "type": "card",
            "id": card.get("id", ""),
            "target_id": card.get("id", ""),
            "date": card.get("date", ""),
            "title": card.get("title", "") or "认知卡片",
            "snippet": card.get("core", "") or card.get("why", ""),
            "_terms": _portrait_terms(body),
        })
    for gap in data.get("gaps", []) or []:
        body = " ".join([gap.get("text", ""), gap.get("direction", "")])
        candidates.append({
            "type": "gap",
            "id": gap.get("id", ""),
            "target_id": gap.get("id", ""),
            "date": gap.get("resolved_at") or gap.get("source", ""),
            "title": "已解决问题" if gap.get("status") == "resolved" else "待解决问题",
            "snippet": gap.get("text", ""),
            "_terms": _portrait_terms(body),
        })
    for action in data.get("actions", []) or []:
        for index, item in enumerate(action.get("evidence", []) or []):
            if isinstance(item, str):
                evidence_text, learning, evidence_date = item, "", action.get("completed_at", "")
                evidence_id = f"{action.get('id', '')}-evidence-{index + 1}"
            else:
                evidence_text = item.get("text", "")
                learning = item.get("learning", "")
                evidence_date = item.get("date", "") or action.get("completed_at", "")
                evidence_id = item.get("id", "") or f"{action.get('id', '')}-evidence-{index + 1}"
            body = " ".join([action.get("title", ""), evidence_text, learning])
            candidates.append({
                "type": "evidence",
                "id": evidence_id,
                "target_id": action.get("id", ""),
                "date": evidence_date,
                "title": f"完成证据 · {action.get('title', '')}",
                "snippet": learning or evidence_text,
                "_terms": _portrait_terms(body),
            })
    return candidates


def _portrait_evidence(text: str, kind: str, candidates: list[dict]) -> list[dict]:
    observation_terms = _portrait_terms(text)
    if not observation_terms:
        return []
    ranked = []
    preferred = {
        "patterns": {"card": 2, "evidence": 1},
        "strengths": {"evidence": 3, "card": 2},
        "blindspots": {"gap": 3, "card": 2},
        "growth": {"evidence": 4, "gap": 2, "card": 1},
    }.get(kind, {})
    for candidate in candidates:
        shared = observation_terms & candidate["_terms"]
        if len(shared) < 2:
            continue
        score = len(shared) * 10 + preferred.get(candidate["type"], 0)
        ranked.append((score, candidate.get("date", ""), candidate))
    ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
    evidence = []
    seen = set()
    for _, _, candidate in ranked:
        key = (candidate["type"], candidate["id"])
        if key in seen:
            continue
        seen.add(key)
        evidence.append({
            key: value
            for key, value in candidate.items()
            if not key.startswith("_")
        })
        if len(evidence) >= 3:
            break
    return evidence


def compute_portrait(data: dict) -> dict:
    """Build a qualitative portrait whose claims can be checked against saved records."""
    ts = data.get("thinking_style", {}) or {}
    cards = data.get("cards", []) or []
    gaps = data.get("gaps", []) or []
    actions = data.get("actions", []) or []
    refs = data.get("reflections", []) or []
    feedback = (data.get("portrait", {}) or {}).get("feedback", {}) or {}
    candidates = _portrait_candidates(data)

    observations = []
    for kind in ("patterns", "strengths", "blindspots", "growth"):
        for text in ts.get(kind, []) or []:
            text = (text or "").strip()
            if not text:
                continue
            observation_id = _portrait_observation_id(kind, text)
            evidence = _portrait_evidence(text, kind, candidates)
            evidence_days = {
                item.get("date")
                for item in evidence
                if item.get("date")
            }
            confidence = (
                "recurring" if len(evidence_days) >= 2
                else "initial" if len(evidence) == 1
                else "initial" if evidence
                else "insufficient"
            )
            observations.append({
                "id": observation_id,
                "kind": kind,
                "text": text,
                "confidence": confidence,
                "evidence_count": len(evidence),
                "evidence": evidence,
                "feedback": feedback.get(observation_id, {}),
            })

    evidence_count = sum(len(action.get("evidence", []) or []) for action in actions)
    steps = [
        {"key": "record", "label": "开始记录", "done": bool(cards)},
        {"key": "act", "label": "形成下一步", "done": bool(actions)},
        {"key": "evidence", "label": "留下完成证据", "done": evidence_count > 0},
        {"key": "review", "label": "形成回顾循环", "done": evidence_count > 0 and len(refs) >= 2},
    ]
    current_index = max((index for index, item in enumerate(steps) if item["done"]), default=-1)
    if current_index < 0:
        stage_label = "尚未开始"
        next_step = "先完成一次对话并确认保存一条认知。"
    elif current_index < len(steps) - 1:
        stage_label = steps[current_index]["label"]
        next_step = {
            0: "把一条认知转成十分钟内能开始的下一步。",
            1: "完成一个行动，并写下实际做了什么。",
            2: "用完成证据做一次阶段回顾。",
        }[current_index]
    else:
        stage_label = "形成回顾循环"
        next_step = "继续用新证据检验、修正或推翻这些观察。"
    practice_stage = {
        "label": stage_label,
        "current_index": current_index,
        "steps": steps,
        "next_step": next_step,
    }

    activity_by_day: dict[str, dict] = {}

    def add_activity(day: str, key: str):
        if not day:
            return
        activity_by_day.setdefault(day, {
            "date": day, "cards": 0, "actions": 0,
            "evidence": 0, "resolved_gaps": 0, "reflections": 0,
        })[key] += 1

    for card in cards:
        add_activity(card.get("date", ""), "cards")
    for action in actions:
        add_activity(action.get("created_at", ""), "actions")
        for item in action.get("evidence", []) or []:
            day = item.get("date", "") if isinstance(item, dict) else action.get("completed_at", "")
            add_activity(day, "evidence")
    for gap in gaps:
        if gap.get("status") == "resolved":
            add_activity(gap.get("resolved_at", ""), "resolved_gaps")
    for reflection in refs:
        add_activity(reflection.get("date", ""), "reflections")
    activity = [activity_by_day[key] for key in sorted(activity_by_day, reverse=True)]

    topic_count: dict[str, int] = {}
    mode_count: dict[str, int] = {}
    for card in cards:
        for topic in card.get("topics", []) or []:
            topic_count[topic] = topic_count.get(topic, 0) + 1
            mode = _bucket_of_topic(topic)
            mode_count[mode] = mode_count.get(mode, 0) + 1
    keywords = [
        {"name": name.lstrip("#"), "count": count}
        for name, count in sorted(topic_count.items(), key=lambda item: (-item[1], item[0]))
    ][:26]
    modes = [
        {"name": name, "count": count}
        for name, count in sorted(mode_count.items(), key=lambda item: (-item[1], item[0]))
    ][:7]

    return {
        "observations": observations,
        "practice_stage": practice_stage,
        "activity": activity,
        "modes": modes,
        "keywords": keywords,
        "summary": {
            "cards": len(cards),
            "actions": len(actions),
            "evidence": evidence_count,
            "open_gaps": sum(1 for gap in gaps if gap.get("status") != "resolved"),
            "reflections": len(refs),
            "confirmed": sum(
                1 for item in observations
                if item.get("feedback", {}).get("judgment") == "confirmed"
            ),
            "rejected": sum(
                1 for item in observations
                if item.get("feedback", {}).get("judgment") == "rejected"
            ),
        },
        "updated": ts.get("updated", ""),
        "source": "saved_records",
    }


def record_portrait_feedback(payload: dict) -> dict:
    observation_id = (payload.get("id") or "").strip()
    judgment = (payload.get("judgment") or "").strip()
    note = (payload.get("note") or "").strip()[:500]
    if judgment not in {"confirmed", "rejected", "clear"}:
        return {"ok": False, "error": "无效的画像反馈。"}
    if judgment == "rejected" and not note:
        return {"ok": False, "error": "请写下哪里不符合，或补充一个反例。"}

    with _lock:
        data = load_data()
        valid_ids = {
            item["id"]
            for item in compute_portrait(data).get("observations", [])
        }
        if observation_id not in valid_ids:
            return {"ok": False, "error": "这条观察已变化，请刷新后再试。"}
        portrait = data.setdefault("portrait", {})
        feedback = portrait.setdefault("feedback", {})
        if judgment == "clear":
            feedback.pop(observation_id, None)
        else:
            feedback[observation_id] = {
                "judgment": judgment,
                "note": note,
                "updated_at": today(),
            }
        save_data(data)
        return {
            "ok": True,
            "id": observation_id,
            "feedback": feedback.get(observation_id, {}),
        }


# ---------------------------------------------------------------------------
# 飞书推送
# ---------------------------------------------------------------------------
def push_feishu(text: str) -> dict:
    cfg = load_config().get("feishu", {})
    url = cfg.get("webhook_url", "")
    if not url:
        return {"ok": False, "msg": "还没配置飞书 webhook_url（在设置里填飞书机器人地址）。反思已存本地不会丢。"}
    payload = {"msg_type": "text", "content": {"text": text}}
    secret = cfg.get("secret", "")
    if secret:
        ts = int(time.time())
        sign_str = f"{ts}\n{secret}"
        digest = hmac.new(sign_str.encode("utf-8"), digestmod=hashlib.sha256).digest()
        payload["timestamp"] = str(ts)
        payload["sign"] = base64.b64encode(digest).decode("utf-8")
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            result = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.URLError as e:
        return {"ok": False, "msg": f"飞书请求失败：{e}"}
    code = result.get("code", result.get("StatusCode", 0))
    if code != 0:
        return {"ok": False, "msg": f"飞书拒绝了消息：{result}"}
    return {"ok": True, "msg": "已送到飞书 ✅"}
