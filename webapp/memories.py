"""回忆模块数据层：记录你和她的日常、纪念日、照片、语录、地点。

存储：
- knowledge/memories/memories.json  —— 结构化数据
- knowledge/memories/photos/        —— 上传的照片（base64 落盘）
"""
import base64
import binascii
import json
import os
import re
import time
from datetime import date, datetime
from pathlib import Path
from threading import Lock

import auth
import storage_policy
from storage import atomic_write_bytes, atomic_write_text

ROOT = Path(__file__).resolve().parents[1]
KNOWLEDGE = ROOT / "knowledge"
USERS_DIR = KNOWLEDGE / "users"
# 旧的全局回忆目录（站长迁移后用各自 users/<id>/memories）
LEGACY_MEM_DIR = KNOWLEDGE / "memories"

_lock = Lock()


# ---------------------------------------------------------------------------
# 每用户隔离：回忆和照片都落到 knowledge/users/<用户id>/memories/ 里
# ---------------------------------------------------------------------------
def _mem_dir() -> Path:
    uid = auth.current_user_id()
    base = (USERS_DIR / str(uid)) if uid is not None else KNOWLEDGE
    return base / "memories"


def _mem_file() -> Path:
    return _mem_dir() / "memories.json"


def photo_dir() -> Path:
    return _mem_dir() / "photos"

DEFAULT = {
    "couple": {"name_a": "", "name_b": "", "anniversary": ""},
    "entries": [],
}

# 条目类型：note 随笔 / quote 语录 / place 地点 / photo 照片 / anniversary 纪念日
EXT_MAP = {"image/jpeg": "jpg", "image/jpg": "jpg", "image/png": "png", "image/gif": "gif", "image/webp": "webp"}
MAX_PHOTOS_PER_ENTRY = 9
LOCAL_PHOTO_KEY = re.compile(r"^memory:[0-9]+:[a-f0-9-]{16,64}$")


def _photo_limit_bytes() -> int:
    try:
        megabytes = max(1, int(os.environ.get("MAX_PHOTO_MB", "").strip()))
    except (TypeError, ValueError):
        megabytes = 6
    return megabytes * storage_policy.MB


MAX_PHOTO_BYTES = _photo_limit_bytes()


def validate_local_photo_keys(keys) -> list[str]:
    keys = keys or []
    if not isinstance(keys, list) or len(keys) > MAX_PHOTOS_PER_ENTRY:
        raise ValueError(f"每条回忆最多保存 {MAX_PHOTOS_PER_ENTRY} 张本机照片。")
    clean = []
    for key in keys:
        value = str(key or "").strip()
        if not LOCAL_PHOTO_KEY.fullmatch(value):
            raise ValueError("本机照片索引无效。")
        clean.append(value)
    return clean


def today() -> date:
    return date.today()


def _new_id() -> str:
    return f"m-{int(time.time() * 1000)}"


def load() -> dict:
    mem_file = _mem_file()
    if not mem_file.exists():
        return json.loads(json.dumps(DEFAULT))
    data = json.loads(mem_file.read_text(encoding="utf-8"))
    for k, v in DEFAULT.items():
        data.setdefault(k, json.loads(json.dumps(v)))
    return data


def save(data: dict) -> None:
    mem_file = _mem_file()
    mem_file.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(mem_file, json.dumps(data, ensure_ascii=False, indent=2))


# ---------------------------------------------------------------------------
# 照片：前端传 data URL（base64），这里解码落盘
# ---------------------------------------------------------------------------
def decode_photo(data_url: str) -> tuple[bytes, str]:
    """校验并解码一张 data URL，返回原始字节和扩展名。"""
    if not isinstance(data_url, str):
        raise ValueError("照片格式无效。")
    header, separator, encoded = data_url.partition(",")
    parts = header[5:].split(";") if header.startswith("data:") else []
    mime = parts[0].lower() if parts else ""
    if not separator or "base64" not in parts[1:] or mime not in EXT_MAP:
        raise ValueError("照片只支持 JPEG、PNG、WebP 或 GIF。")
    max_encoded_length = ((MAX_PHOTO_BYTES + 2) // 3) * 4 + 4
    if len(encoded) > max_encoded_length:
        raise ValueError(
            f"单张照片不能超过 {storage_policy.format_bytes(MAX_PHOTO_BYTES)}。"
        )
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("照片数据损坏，无法保存。") from exc
    if len(raw) > MAX_PHOTO_BYTES:
        raise ValueError(
            f"单张照片不能超过 {storage_policy.format_bytes(MAX_PHOTO_BYTES)}。"
        )
    return raw, EXT_MAP[mime]


def save_photo(data_url: str, entry_id: str, idx: int) -> str:
    """保存一张已校验的 base64 data URL 照片，返回文件名。"""
    raw, ext = decode_photo(data_url)
    pdir = photo_dir()
    pdir.mkdir(parents=True, exist_ok=True)
    fname = f"{entry_id}-{idx}.{ext}"
    atomic_write_bytes(pdir / fname, raw)
    return fname


# ---------------------------------------------------------------------------
# 增删查
# ---------------------------------------------------------------------------
def add_entry(payload: dict) -> dict:
    raw_photos = payload.get("photos", [])
    if not isinstance(raw_photos, list):
        raise ValueError("照片列表格式无效。")
    if len(raw_photos) > MAX_PHOTOS_PER_ENTRY:
        raise ValueError(f"每条回忆最多上传 {MAX_PHOTOS_PER_ENTRY} 张照片。")
    prepared = [decode_photo(data_url) for data_url in raw_photos]
    local_photos = validate_local_photo_keys(payload.get("local_photos", []))
    if len(prepared) + len(local_photos) > MAX_PHOTOS_PER_ENTRY:
        raise ValueError(f"每条回忆最多保存 {MAX_PHOTOS_PER_ENTRY} 张照片。")

    with _lock:
        data = load()
        eid = _new_id()
        photos = []
        try:
            pdir = photo_dir()
            if prepared:
                pdir.mkdir(parents=True, exist_ok=True)
            for i, (raw, ext) in enumerate(prepared):
                fname = f"{eid}-{i}.{ext}"
                atomic_write_bytes(pdir / fname, raw)
                photos.append(fname)
            entry = {
                "id": eid,
                "type": payload.get("type", "note"),
                "date": payload.get("date") or today().isoformat(),
                "title": payload.get("title", "").strip(),
                "text": payload.get("text", "").strip(),
                "quote_by": payload.get("quote_by", "").strip(),
                "place_name": payload.get("place_name", "").strip(),
                "mood": payload.get("mood", "").strip(),
                "event_date": payload.get("event_date", "").strip(),
                "recurring": bool(payload.get("recurring", False)),
                "photos": photos,
                "local_photos": local_photos,
                "created": datetime.now().isoformat(timespec="seconds"),
            }
            data["entries"].append(entry)
            save(data)
            return entry
        except Exception:
            for filename in photos:
                (photo_dir() / filename).unlink(missing_ok=True)
            raise


def delete_entry(eid: str) -> bool:
    with _lock:
        data = load()
        before = len(data["entries"])
        kept = []
        for e in data["entries"]:
            if e.get("id") == eid:
                pdir = photo_dir()
                for ph in e.get("photos", []):
                    try:
                        (pdir / ph).unlink(missing_ok=True)
                    except Exception:
                        pass
            else:
                kept.append(e)
        data["entries"] = kept
        save(data)
        return len(kept) < before


def localize_entry_photos(eid: str, local_keys) -> dict:
    """确认照片已写入浏览器后，删除对应服务器文件并保留本机索引。"""
    keys = validate_local_photo_keys(local_keys)
    with _lock:
        data = load()
        entry = next((item for item in data["entries"] if item.get("id") == eid), None)
        if not entry:
            raise ValueError("找不到这条回忆。")
        server_photos = list(entry.get("photos", []))
        if not server_photos:
            return {"ok": True, "localized": 0, "freed_bytes": 0}
        if len(keys) != len(server_photos):
            raise ValueError("本机照片数量与服务器照片不一致，未删除服务器副本。")

        entry["local_photos"] = keys
        entry["photos"] = []
        save(data)

        freed = 0
        localized_keys = []
        remaining_files = []
        pdir = photo_dir()
        for filename, key in zip(server_photos, keys):
            path = pdir / filename
            try:
                size = path.stat().st_size
                path.unlink(missing_ok=True)
                if path.exists():
                    remaining_files.append(filename)
                else:
                    freed += size
                    localized_keys.append(key)
            except OSError:
                remaining_files.append(filename)
        if remaining_files:
            entry["local_photos"] = localized_keys
            entry["photos"] = remaining_files
            save(data)
        return {
            "ok": not remaining_files,
            "localized": len(localized_keys),
            "freed_bytes": freed,
            "remaining": len(remaining_files),
        }


def local_storage_status() -> dict:
    data = load()
    server_files = []
    local_count = 0
    pdir = photo_dir()
    for entry in data.get("entries", []):
        local_count += len(entry.get("local_photos", []))
        for filename in entry.get("photos", []):
            path = pdir / filename
            if path.exists():
                server_files.append(path)
    server_bytes = 0
    for path in server_files:
        try:
            server_bytes += path.stat().st_size
        except OSError:
            continue
    return {
        "server_count": len(server_files),
        "server_bytes": server_bytes,
        "local_count": local_count,
    }


def set_couple(name_a: str, name_b: str, anniversary: str) -> dict:
    with _lock:
        data = load()
        data["couple"] = {"name_a": name_a.strip(), "name_b": name_b.strip(), "anniversary": anniversary.strip()}
        save(data)
        return data["couple"]


# ---------------------------------------------------------------------------
# 计算：在一起天数、里程碑、纪念日倒数
# ---------------------------------------------------------------------------
def _parse_date(s: str):
    for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except (ValueError, TypeError):
            continue
    return None


def _next_occurrence(d: date, recurring: bool):
    """recurring 表示每年重复（生日/纪念日）；返回下一次发生日期与剩余天数。"""
    t = today()
    if not recurring:
        return d, (d - t).days
    nxt = d.replace(year=t.year)
    if nxt < t:
        try:
            nxt = d.replace(year=t.year + 1)
        except ValueError:  # 2/29
            nxt = date(t.year + 1, 3, 1)
    return nxt, (nxt - t).days


def compute(data: dict) -> dict:
    out = {"days_together": None, "next_milestone": None, "countdowns": []}
    anni = _parse_date(data["couple"].get("anniversary", ""))
    if anni:
        days = (today() - anni).days
        out["days_together"] = days
        if days >= 0:
            nxt_hundred = ((days // 100) + 1) * 100
            out["next_milestone"] = {"days": nxt_hundred, "remaining": nxt_hundred - days}

    for e in data["entries"]:
        if e.get("type") == "anniversary":
            ed = _parse_date(e.get("event_date") or e.get("date"))
            if not ed:
                continue
            nxt, remaining = _next_occurrence(ed, e.get("recurring", False))
            if remaining is not None and remaining >= 0:
                out["countdowns"].append({
                    "id": e["id"], "title": e.get("title") or "纪念日",
                    "date": nxt.isoformat(), "remaining": remaining,
                })
    out["countdowns"].sort(key=lambda x: x["remaining"])
    return out


def get_all() -> dict:
    data = load()
    comp = compute(data)
    entries = sorted(data["entries"], key=lambda e: e.get("date", ""), reverse=True)
    for e in entries:
        e["photo_urls"] = [f"/memories-photos/{p}" for p in e.get("photos", [])]
        e["local_photo_keys"] = list(e.get("local_photos", []))
    stats = {
        "total": len(entries),
        "photos": sum(len(e.get("photos", [])) for e in entries),
        "places": sum(1 for e in entries if e.get("type") == "place"),
        "quotes": sum(1 for e in entries if e.get("type") == "quote"),
        "notes": sum(1 for e in entries if e.get("type") == "note"),
    }
    return {"couple": data["couple"], "entries": entries, "compute": comp, "stats": stats}
