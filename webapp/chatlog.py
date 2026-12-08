"""对话分析模块数据层：导入微信聊天记录、按天存储、保存关系分析。

存储（每用户隔离，落到 knowledge/users/<用户id>/chatlogs/）：
- sessions.json        —— 会话索引 + 每次导入的元信息 + 分析结果
- raw/<会话id>.txt     —— 导入的原始聊天文本（分析时才读，UI 默认不回显全文）

设计取自 memories.py：同样用 auth.current_user_id() 做用户隔离。
"""
import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from threading import Lock

import auth
import storage_policy
from storage import atomic_write_text

ROOT = Path(__file__).resolve().parents[1]
KNOWLEDGE = ROOT / "knowledge"
USERS_DIR = KNOWLEDGE / "users"

_lock = Lock()


def _env_megabytes(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, "").strip())) * storage_policy.MB
    except (TypeError, ValueError):
        return default * storage_policy.MB


MAX_IMPORT_BYTES = _env_megabytes("MAX_CHAT_IMPORT_MB", 5)
MAX_SESSION_BYTES = _env_megabytes("MAX_CHAT_SESSION_MB", 10)
LOCAL_CHAT_KEY = re.compile(r"^chat:[0-9]+:[a-f0-9-]{16,64}$")


def validate_local_storage_key(key: str) -> str:
    value = str(key or "").strip()
    if not LOCAL_CHAT_KEY.fullmatch(value):
        raise ValueError("本机聊天索引无效。")
    return value

# 单段喂给模型的最大字符数；blob 模式下超过就分段做 map-reduce
CHUNK_CHARS = 6000

# 微信里这些是非文字消息，喂给模型时只保留占位，不影响“互动频率”统计
MEDIA_MARKERS = {
    "[图片]": "（图片）", "[视频]": "（视频）", "[语音]": "（语音）",
    "[动画表情]": "（表情）", "[表情]": "（表情）", "[文件]": "（文件）",
    "[位置]": "（位置）", "[转账]": "（转账）", "[红包]": "（红包）",
    "[链接]": "（链接）", "[聊天记录]": "（聊天记录）", "[名片]": "（名片）",
}

# 头部行：name + 时间 或 时间 + name 两种都认
_DT = r"(?P<dt>\d{4}[-/]\d{1,2}[-/]\d{1,2}\s+\d{1,2}:\d{2}(?::\d{2})?)"
_HEAD_NAME_FIRST = re.compile(r"^(?P<name>.+?)\s+" + _DT + r"\s*$")
_HEAD_DT_FIRST = re.compile(r"^" + _DT + r"\s+(?P<name>.+?)\s*$")


def _mem_dir() -> Path:
    uid = auth.current_user_id()
    base = (USERS_DIR / str(uid)) if uid is not None else KNOWLEDGE
    d = base / "chatlogs"
    return d


def _sessions_file() -> Path:
    return _mem_dir() / "sessions.json"


def _raw_dir() -> Path:
    return _mem_dir() / "raw"


def _raw_file(sid: str) -> Path:
    return _raw_dir() / f"{sid}.txt"


def _new_id() -> str:
    return f"cl-{int(time.time() * 1000)}"


# ---------------------------------------------------------------------------
# 解析：微信导出的 txt → 标准化消息
# ---------------------------------------------------------------------------
def _parse_head(line: str):
    """返回 (name, datetime_str) 或 None。"""
    m = _HEAD_NAME_FIRST.match(line)
    if m:
        return m.group("name").strip(), m.group("dt")
    m = _HEAD_DT_FIRST.match(line)
    if m:
        return m.group("name").strip(), m.group("dt")
    return None


def _norm_date(dt_str: str) -> str:
    """把 '2024-01-15 12:30:45' / '2024/1/5 9:3' 规范成 YYYY-MM-DD。"""
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M"):
        try:
            return datetime.strptime(dt_str.strip(), fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    # 兜底：只取日期那一截
    m = re.match(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", dt_str)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return ""


def _norm_time(dt_str: str) -> str:
    m = re.search(r"(\d{1,2}:\d{2}(?::\d{2})?)", dt_str)
    return m.group(1) if m else ""


def parse_wechat(text: str) -> dict:
    """把微信导出的纯文本解析成消息列表 + 说话人统计。容错优先。"""
    messages = []
    cur = None  # 当前消息 {date, time, speaker, lines:[]}

    def flush():
        nonlocal cur
        if cur is None:
            return
        body = "\n".join(cur["lines"]).strip()
        kind = "text"
        if body in MEDIA_MARKERS:
            kind = "media"
            body = MEDIA_MARKERS[body]
        messages.append({
            "date": cur["date"], "time": cur["time"],
            "speaker": cur["speaker"], "kind": kind, "text": body,
        })
        cur = None

    for raw in (text or "").splitlines():
        head = _parse_head(raw.rstrip())
        if head:
            flush()
            name, dt = head
            cur = {"date": _norm_date(dt), "time": _norm_time(dt), "speaker": name, "lines": []}
        elif cur is not None:
            cur["lines"].append(raw)
        # 头部之前的零散行（如导出文件标题）直接忽略
    flush()

    # 丢掉完全空的消息
    messages = [m for m in messages if m["text"] or m["kind"] == "media"]

    # 说话人统计
    counts = {}
    for m in messages:
        counts[m["speaker"]] = counts.get(m["speaker"], 0) + 1
    speakers = sorted(
        [{"name": n, "count": c} for n, c in counts.items()],
        key=lambda x: x["count"], reverse=True,
    )
    days = sorted({m["date"] for m in messages if m["date"]})
    return {"messages": messages, "speakers": speakers, "days": days}


# ---------------------------------------------------------------------------
# 会话索引读写
# ---------------------------------------------------------------------------
def _load_sessions() -> dict:
    f = _sessions_file()
    if not f.exists():
        return {"sessions": []}
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        return {"sessions": []}


def _save_sessions(data: dict) -> None:
    f = _sessions_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(f, json.dumps(data, ensure_ascii=False, indent=2))


def import_session(
    name: str,
    text: str,
    storage_mode: str = "server",
    local_storage_key: str = "",
) -> dict:
    """保存一段聊天记录（先不分析）。返回会话摘要。

    两种模式自动判定：
    - structured：微信导出格式（每条带「昵称 + 时间」），能解析出消息和说话人；
    - blob：整段粘贴、没有昵称/时间的文本（用户主用路径）——交给模型推断说话人。
    """
    if not (text or "").strip():
        raise ValueError("内容是空的，请粘贴或上传聊天记录文本。")
    text_bytes = len(text.encode("utf-8"))
    if text_bytes > MAX_IMPORT_BYTES:
        raise ValueError(
            f"单次导入不能超过 {storage_policy.format_bytes(MAX_IMPORT_BYTES)}。"
        )
    parsed = parse_wechat(text)
    structured = bool(parsed["messages"])
    storage_mode = "local" if storage_mode == "local" else "server"
    if storage_mode == "local":
        local_storage_key = validate_local_storage_key(local_storage_key)
    with _lock:
        sid = _new_id()
        if storage_mode == "server":
            _raw_dir().mkdir(parents=True, exist_ok=True)
            atomic_write_text(_raw_file(sid), text)
        if structured:
            record = {
                "id": sid,
                "name": (name or "").strip() or f"对话 {datetime.now().strftime('%m-%d %H:%M')}",
                "imported_at": datetime.now().isoformat(timespec="seconds"),
                "mode": "structured",
                "msg_count": len(parsed["messages"]),
                "day_count": len(parsed["days"]),
                "speakers": parsed["speakers"],
                "first_day": parsed["days"][0] if parsed["days"] else "",
                "last_day": parsed["days"][-1] if parsed["days"] else "",
                "me_name": "",
                "analysis": None,
                "analyzed_at": "",
                "storage_mode": storage_mode,
                "local_storage_key": local_storage_key,
            }
        else:
            # blob：按非空行数粗略统计「条数」，说话人由模型推断
            line_count = len([l for l in text.splitlines() if l.strip()])
            record = {
                "id": sid,
                "name": (name or "").strip() or f"对话 {datetime.now().strftime('%m-%d %H:%M')}",
                "imported_at": datetime.now().isoformat(timespec="seconds"),
                "mode": "blob",
                "msg_count": line_count,
                "day_count": 0,
                "speakers": [],
                "first_day": "",
                "last_day": "",
                "me_name": "",
                "analysis": None,
                "analyzed_at": "",
                "storage_mode": storage_mode,
                "local_storage_key": local_storage_key,
            }
        data = _load_sessions()
        data["sessions"].append(record)
        _save_sessions(data)
    return {
        "id": sid, "name": record["name"], "mode": record["mode"],
        "speakers": record["speakers"],
        "msg_count": record["msg_count"], "day_count": record["day_count"],
        "first_day": record["first_day"], "last_day": record["last_day"],
        "storage_mode": storage_mode,
        "local_storage_key": local_storage_key,
    }


def append_to_session(sid: str, text: str, full_text: str = "") -> dict:
    """把新的一段对话追加到已有会话的原文末尾，并重新统计条数/天数/说话人。
    旧的分析结果保留（标记为已过时），用户可以在累积后的全文上重新分析。"""
    if not (text or "").strip():
        raise ValueError("追加的内容是空的。")
    text_bytes = len(text.encode("utf-8"))
    if text_bytes > MAX_IMPORT_BYTES:
        raise ValueError(
            f"单次追加不能超过 {storage_policy.format_bytes(MAX_IMPORT_BYTES)}。"
        )
    with _lock:
        data = _load_sessions()
        rec = next((s for s in data["sessions"] if s.get("id") == sid), None)
        if not rec:
            raise ValueError("找不到这段对话。")
        storage_mode = rec.get("storage_mode", "server")
        if storage_mode == "local":
            combined = (full_text or "").strip()
            if not combined:
                raise ValueError("本机聊天原文缺失，无法追加。")
        else:
            f = _raw_file(sid)
            old = f.read_text(encoding="utf-8") if f.exists() else ""
            sep = "\n\n----（追加于 %s）----\n" % datetime.now().strftime("%Y-%m-%d %H:%M")
            combined = (old.rstrip() + sep + text.strip() + "\n") if old.strip() else text.strip() + "\n"
        if len(combined.encode("utf-8")) > MAX_SESSION_BYTES:
            raise ValueError(
                f"单个聊天会话累计不能超过 {storage_policy.format_bytes(MAX_SESSION_BYTES)}。"
            )
        if storage_mode == "server":
            _raw_dir().mkdir(parents=True, exist_ok=True)
            atomic_write_text(f, combined)
        # 在合并后的全文上重新解析，刷新统计
        parsed = parse_wechat(combined)
        if parsed["messages"]:
            rec["mode"] = "structured"
            rec["msg_count"] = len(parsed["messages"])
            rec["day_count"] = len(parsed["days"])
            rec["speakers"] = parsed["speakers"]
            rec["first_day"] = parsed["days"][0] if parsed["days"] else ""
            rec["last_day"] = parsed["days"][-1] if parsed["days"] else ""
        else:
            rec["mode"] = "blob"
            rec["msg_count"] = len([l for l in combined.splitlines() if l.strip()])
        rec["appended_at"] = datetime.now().isoformat(timespec="seconds")
        if rec.get("analysis"):
            rec["analysis_stale"] = True   # 内容变了，旧分析已过时
        _save_sessions(data)
    return {
        "id": sid, "name": rec["name"], "mode": rec["mode"],
        "speakers": rec.get("speakers", []),
        "msg_count": rec["msg_count"], "day_count": rec["day_count"],
        "first_day": rec.get("first_day", ""), "last_day": rec.get("last_day", ""),
        "storage_mode": storage_mode,
        "local_storage_key": rec.get("local_storage_key", ""),
    }


def get_session(sid: str) -> dict:
    for s in _load_sessions().get("sessions", []):
        if s.get("id") == sid:
            return s
    return None


def raw_text(sid: str) -> str:
    """读出某段对话导入时保存的原文（没有则空串）。"""
    f = _raw_file(sid)
    if not f.exists():
        return ""
    try:
        return f.read_text(encoding="utf-8")
    except Exception:
        return ""


def list_sessions() -> dict:
    """会话列表（不含原文，含分析摘要）。"""
    out = []
    for s in _load_sessions().get("sessions", []):
        mode = s.get("mode") or ("structured" if s.get("speakers") else "blob")
        out.append({
            "id": s["id"], "name": s["name"], "imported_at": s["imported_at"],
            "mode": mode,
            "msg_count": s["msg_count"], "day_count": s["day_count"],
            "first_day": s.get("first_day", ""), "last_day": s.get("last_day", ""),
            "me_name": s.get("me_name", ""),
            "speakers": s.get("speakers", []),
            "analyzed": bool(s.get("analysis")),
            "analyzed_at": s.get("analyzed_at", ""),
            "analysis_stale": bool(s.get("analysis_stale")),
            "swap": bool(s.get("swap")),
            "storage_mode": s.get("storage_mode", "server"),
            "local_storage_key": s.get("local_storage_key", ""),
        })
    out.sort(key=lambda x: x["imported_at"], reverse=True)
    return {"sessions": out}


def delete_session(sid: str) -> bool:
    with _lock:
        data = _load_sessions()
        before = len(data["sessions"])
        data["sessions"] = [s for s in data["sessions"] if s.get("id") != sid]
        _save_sessions(data)
        try:
            _raw_file(sid).unlink(missing_ok=True)
        except Exception:
            pass
        return len(data["sessions"]) < before


def localize_session(sid: str, local_storage_key: str) -> dict:
    """浏览器确认本机写入成功后，删除服务器聊天原文。"""
    key = validate_local_storage_key(local_storage_key)
    with _lock:
        data = _load_sessions()
        rec = next((s for s in data["sessions"] if s.get("id") == sid), None)
        if not rec:
            raise ValueError("找不到这段对话。")
        if rec.get("storage_mode") == "local":
            return {"ok": True, "localized": False, "freed_bytes": 0}
        raw_file = _raw_file(sid)
        if not raw_file.exists():
            raise ValueError("服务器原文不存在，未切换本机存储。")

        try:
            size = raw_file.stat().st_size
        except OSError:
            size = 0
        rec["storage_mode"] = "local"
        rec["local_storage_key"] = key
        _save_sessions(data)
        try:
            raw_file.unlink(missing_ok=True)
        except OSError:
            rec["storage_mode"] = "server"
            rec["local_storage_key"] = ""
            _save_sessions(data)
            raise ValueError("服务器原文删除失败，已保留服务器副本。")
        if raw_file.exists():
            rec["storage_mode"] = "server"
            rec["local_storage_key"] = ""
            _save_sessions(data)
            raise ValueError("服务器原文删除失败，已保留服务器副本。")
        return {"ok": True, "localized": True, "freed_bytes": size}


def local_storage_status() -> dict:
    sessions = _load_sessions().get("sessions", [])
    server_count = 0
    server_bytes = 0
    local_count = 0
    for session in sessions:
        if session.get("storage_mode", "server") == "local":
            local_count += 1
            continue
        path = _raw_file(session.get("id", ""))
        try:
            server_bytes += path.stat().st_size
            server_count += 1
        except OSError:
            continue
    return {
        "server_count": server_count,
        "server_bytes": server_bytes,
        "local_count": local_count,
    }


def save_analysis(sid: str, me_name: str, analysis: dict, swap: bool = False) -> None:
    with _lock:
        data = _load_sessions()
        for s in data["sessions"]:
            if s.get("id") == sid:
                s["me_name"] = me_name
                s["analysis"] = analysis
                s["analyzed_at"] = datetime.now().isoformat(timespec="seconds")
                s["swap"] = bool(swap)
                s["analysis_stale"] = False
                break
        _save_sessions(data)


# ---------------------------------------------------------------------------
# 分析用：按天取出对话文本（用于 map 阶段），并对单日做字符预算截断
# ---------------------------------------------------------------------------
def _load_messages(sid: str) -> list:
    f = _raw_file(sid)
    if not f.exists():
        return []
    return parse_wechat(f.read_text(encoding="utf-8"))["messages"]


def _label(speaker: str, me_name: str) -> str:
    return "我" if speaker == me_name else "她"


def days_for_analysis(sid: str, me_name: str, max_days: int = 0,
                       per_day_chars: int = 6000) -> list:
    """返回 [{date, text, msg_count}]，按时间正序。

    max_days>0 时只取最近的若干天；单日文本超 per_day_chars 时保留最后一段（最近的对话）。
    """
    return days_for_analysis_text(
        raw_text(sid),
        me_name,
        max_days=max_days,
        per_day_chars=per_day_chars,
    )


def days_for_analysis_text(
    text: str,
    me_name: str,
    max_days: int = 0,
    per_day_chars: int = 6000,
) -> list:
    messages = parse_wechat(text)["messages"]
    by_day = {}
    for m in messages:
        d = m.get("date") or "未标日期"
        by_day.setdefault(d, []).append(m)
    ordered_days = sorted(by_day.keys())
    if max_days and max_days > 0:
        ordered_days = ordered_days[-max_days:]

    out = []
    for d in ordered_days:
        lines = [f"{_label(m['speaker'], me_name)}：{m['text']}" for m in by_day[d]]
        text = "\n".join(lines)
        if len(text) > per_day_chars:
            text = "…（前略）\n" + text[-per_day_chars:]
        out.append({"date": d, "text": text, "msg_count": len(by_day[d])})
    return out


def names_from_session(sid: str, me_name: str):
    """根据会话里的说话人，推断 (我的名字, 她的名字)。"""
    s = get_session(sid)
    speakers = [sp["name"] for sp in (s.get("speakers", []) if s else [])]
    her = next((n for n in speakers if n != me_name), "她")
    return me_name or "我", her


# ---------------------------------------------------------------------------
# blob 模式：整段无昵称文本，按字符长度分段（在换行处切，尽量不劈断句子）
# ---------------------------------------------------------------------------
def chunk_text(text: str, max_chars: int = CHUNK_CHARS) -> list:
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= max_chars:
        return [text]
    chunks, buf, size = [], [], 0
    for line in text.splitlines():
        ln = len(line) + 1
        if size + ln > max_chars and buf:
            chunks.append("\n".join(buf))
            buf, size = [], 0
        buf.append(line)
        size += ln
    if buf:
        chunks.append("\n".join(buf))
    return chunks


def chunks_for_analysis(sid: str, max_chars: int = CHUNK_CHARS) -> list:
    """blob 模式取分段：返回 [{idx, label, text}]，按原文顺序。"""
    return chunks_for_analysis_text(raw_text(sid), max_chars)


def chunks_for_analysis_text(text: str, max_chars: int = CHUNK_CHARS) -> list:
    parts = chunk_text(text, max_chars)
    n = len(parts)
    out = []
    for i, p in enumerate(parts):
        label = f"片段 {i + 1}/{n}" if n > 1 else "全文"
        out.append({"idx": i, "label": label, "text": p})
    return out
