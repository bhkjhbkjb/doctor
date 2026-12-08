"""轻量词法检索：字段关键词 + 中文 bigram TF-IDF + 时间/状态加权。

零外部依赖。检索对象包括认知卡片、缺口、行动（含完成证据）、反思、个人事实。
使用短编号 [S1]/[S2]/... 而非 UUID，避免模型幻觉来源 ID。
"""
from __future__ import annotations

import math
import re
import time
from pathlib import Path
from threading import Lock

ROOT = Path(__file__).resolve().parent

_TYPE_ORDER = {"card": 0, "evidence": 1, "action": 2, "gap": 3, "reflection": 4, "fact": 5}
_STOP_TERMS = {
    "一个", "一种", "这个", "自己", "不是", "可以", "需要", "没有", "已经",
    "正在", "可能", "时候", "对于", "通过", "更加", "仍然", "容易", "能够",
    "用户", "他的", "他们", "我们", "什么", "如何", "因为", "所以",
}
_FIELD_WEIGHTS = {"title": 3, "topic": 2, "core": 2, "why": 1, "extend": 1, "text": 1, "snippet": 1}
_TIME_DECAY_HALF_LIFE = 30.0
_STATUS_BOOST = {"done": 1.15, "active": 1.1, "resolved": 1.05, "open": 1.0, "archived": 0.8}

_INDEX_CACHE: dict[int, dict] = {}
_cache_lock = Lock()


def _tokens(text: str) -> list[str]:
    value = str(text or "").lower()
    words: list[str] = []
    for m in re.finditer(r"[a-z0-9_]{2,}", value):
        words.append(m.group(0))
    chinese = "".join(ch if "一" <= ch <= "鿿" else " " for ch in value)
    for chunk in chinese.split():
        if len(chunk) <= 2:
            if chunk and chunk not in _STOP_TERMS:
                words.append(chunk)
        else:
            for index in range(len(chunk) - 1):
                bigram = chunk[index:index + 2]
                if bigram not in _STOP_TERMS:
                    words.append(bigram)
    return words


def _now_ts() -> float:
    return time.time()


def _days_ago(date_str: str) -> float:
    if not date_str:
        return 365.0
    try:
        from datetime import date
        d = date.fromisoformat(date_str[:10])
        return max(0.0, (date.today() - d).days)
    except (ValueError, TypeError):
        return 365.0


def build_index(data: dict) -> dict:
    """把知识库归一化成候选列表 + 词频统计。"""
    candidates: list[dict] = []
    df: dict[str, int] = {}
    card_counter = 0
    for card in data.get("cards", []) or []:
        card_counter += 1
        body_parts = [card.get("title", ""), card.get("core", ""), card.get("why", ""), card.get("extend", "")]
        topics = card.get("topics", []) or []
        snippet = (card.get("core", "") or card.get("why", ""))[:120]
        candidate = {
            "id": f"card-{card.get('id', '')}",
            "type": "card",
            "date": card.get("date", ""),
            "title": card.get("title", "") or "认知卡片",
            "snippet": snippet or card.get("title", ""),
            "_tokens": [],
            "_field_tokens": {
                "title": _tokens(card.get("title", "")),
                "topic": _tokens(" ".join(topics)),
                "core": _tokens(card.get("core", "")),
                "why": _tokens(card.get("why", "")),
                "extend": _tokens(card.get("extend", "")),
            },
            "_status": "active" if card_counter <= 15 else "open",
        }
        candidates.append(candidate)
    for gap in data.get("gaps", []) or []:
        status = "resolved" if gap.get("status") == "resolved" else "open"
        body = " ".join([gap.get("text", ""), gap.get("direction", "")])
        candidate = {
            "id": f"gap-{gap.get('id', '')}",
            "type": "gap",
            "date": gap.get("source", ""),
            "title": "已解决问题" if status == "resolved" else "待解决问题",
            "snippet": (gap.get("text", "") or "")[:120],
            "_tokens": _tokens(body),
            "_field_tokens": {"text": _tokens(gap.get("text", "")), "why": _tokens(gap.get("direction", ""))},
            "_status": status,
        }
        candidates.append(candidate)
    for action in data.get("actions", []) or []:
        status = action.get("status", "active")
        base_tokens = _tokens(action.get("title", ""))
        candidate = {
            "id": f"action-{action.get('id', '')}",
            "type": "action",
            "date": action.get("completed_at") or action.get("created_at", ""),
            "title": action.get("title", "") or "行动",
            "snippet": (action.get("why", "") or action.get("title", ""))[:120],
            "_tokens": base_tokens,
            "_field_tokens": {"title": _tokens(action.get("title", "")), "why": _tokens(action.get("why", ""))},
            "_status": status,
        }
        candidates.append(candidate)
        for item in action.get("evidence", []) or []:
            evidence_text = item.get("text", "") if isinstance(item, dict) else str(item)
            learning = item.get("learning", "") if isinstance(item, dict) else ""
            body = " ".join([action.get("title", ""), evidence_text, learning])
            ev_id = item.get("id", "") if isinstance(item, dict) else ""
            candidate = {
                "id": f"evidence-{ev_id}",
                "type": "evidence",
                "date": item.get("date", "") if isinstance(item, dict) else "",
                "title": f"完成证据 · {action.get('title', '')}",
                "snippet": (learning or evidence_text)[:120],
                "_tokens": _tokens(body),
                "_field_tokens": {"text": _tokens(evidence_text), "why": _tokens(learning)},
                "_status": "done",
            }
            candidates.append(candidate)
    for ref in (data.get("reflections", []) or [])[-3:]:
        text = ref.get("text", "") or ""
        candidate = {
            "id": f"reflection-{ref.get('date', '')}",
            "type": "reflection",
            "date": ref.get("date", ""),
            "title": f"成长反思 · {ref.get('date', '')}",
            "snippet": text[:120],
            "_tokens": _tokens(text),
            "_field_tokens": {"text": _tokens(text)},
            "_status": "done",
        }
        candidates.append(candidate)
    memory = data.get("conversation_memory", {}) or {}
    for fact in memory.get("facts", []) or []:
        if fact.get("status", "active") != "active":
            continue
        text = fact.get("text", "")
        candidate = {
            "id": f"fact-{fact.get('id', '')}",
            "type": "fact",
            "date": fact.get("updated_at", ""),
            "title": f"个人事实（{ {'stable': '稳定事实', 'goal': '目标', 'boundary': '边界'}.get(fact.get('kind', 'stable'), '事实')}）",
            "snippet": text[:120],
            "_tokens": _tokens(text),
            "_field_tokens": {"text": _tokens(text)},
            "_status": "active",
        }
        candidates.append(candidate)
    for candidate in candidates:
        all_tokens: list[str] = []
        for tokens in candidate["_field_tokens"].values():
            all_tokens.extend(tokens)
        candidate["_tokens"] = all_tokens
        for tok in all_tokens:
            df[tok] = df.get(tok, 0) + 1
    return {"candidates": candidates, "df": df, "N": len(candidates)}


def _idf(df: dict[str, int], N: int, term: str) -> float:
    return math.log(1.0 + N / df.get(term, 1))


def retrieve(
    index: dict,
    query: str,
    k: int = 5,
    types: list[str] | None = None,
    min_score: float = 0.08,
    user_id: int | None = None,
) -> list[dict]:
    """返回 [{id, type, date, title, snippet, score, ref}]，ref 为 [S1] 编号。"""
    if not index or not index.get("candidates"):
        return []
    query_tokens = _tokens(query)
    if not query_tokens:
        return []
    df = index["df"]
    N = index["N"]
    now = _now_ts()
    scores: list[tuple[float, int, dict]] = []
    for idx, candidate in enumerate(index["candidates"]):
        if types and candidate["type"] not in types:
            continue
        field_score = 0.0
        for field_name, field_tokens in candidate["_field_tokens"].items():
            if not field_tokens:
                continue
            overlap = len(set(query_tokens) & set(field_tokens))
            if overlap > 0:
                weight = _FIELD_WEIGHTS.get(field_name, 1)
                field_score += overlap * weight
        if field_score > 0:
            field_score = math.log(1 + field_score)
        candidate_tokens = candidate["_tokens"]
        if not candidate_tokens:
            continue
        query_vec = {t: _idf(df, N, t) for t in query_tokens}
        cand_vec = {t: _idf(df, N, t) for t in set(candidate_tokens)}
        dot = sum(query_vec.get(t, 0) * cand_vec.get(t, 0) for t in set(query_tokens) & set(candidate_tokens))
        q_norm = math.sqrt(sum(v ** 2 for v in query_vec.values())) or 1.0
        c_norm = math.sqrt(sum(v ** 2 for v in cand_vec.values())) or 1.0
        cosine = dot / (q_norm * c_norm)
        score = field_score * 0.6 + cosine * 0.4
        if score < min_score:
            continue
        days = _days_ago(candidate.get("date", ""))
        time_boost = 2 ** (-days / _TIME_DECAY_HALF_LIFE)
        score *= 0.7 + 0.3 * time_boost
        status = candidate.get("_status", "")
        score *= _STATUS_BOOST.get(status, 1.0)
        if score >= min_score:
            scores.append((score, idx, candidate))
    scores.sort(key=lambda x: (-x[0], x[1]))
    results = []
    for rank, (score, _, candidate) in enumerate(scores[:k]):
        results.append({
            "id": candidate["id"],
            "type": candidate["type"],
            "date": candidate["date"],
            "title": candidate["title"],
            "snippet": candidate["snippet"],
            "score": round(score, 4),
            "ref": f"[S{rank + 1}]",
        })
    return results


def scored_context(items: list[dict]) -> str:
    """把检索结果拼成提示词注入块。如果没有结果返回空字符串。"""
    if not items:
        return ""
    lines = ["【可引用的个人记录】"]
    for item in items:
        type_label = {"card": "卡片", "gap": "缺口", "action": "行动", "evidence": "证据", "reflection": "反思", "fact": "事实"}.get(item["type"], item["type"])
        date_part = f"（{item['date']}）" if item.get("date") else ""
        snippet = (item.get("snippet") or "")[:180]
        lines.append(f"{item['ref']} {type_label}「{item['title']}」{date_part}：{snippet}")
    lines.append("引用规则：你用到某条记录时，在该句末尾标注对应编号如（[S1]）；没有相关记录就不引用，不要编造编号。")
    return "\n".join(lines)


def invalidate_cache(user_id: int | None = None) -> None:
    with _cache_lock:
        if user_id is not None:
            _INDEX_CACHE.pop(user_id, None)
        else:
            _INDEX_CACHE.clear()
