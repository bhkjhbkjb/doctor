"""用户存储配额、请求体上限和服务器磁盘保护。"""

import os
import shutil
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
USERS_DIR = ROOT / "knowledge" / "users"
MB = 1024 * 1024


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, "").strip()))
    except (TypeError, ValueError):
        return default


USER_STORAGE_LIMIT_BYTES = _env_int("USER_STORAGE_LIMIT_MB", 200) * MB
MAX_REQUEST_BYTES = _env_int("MAX_REQUEST_MB", 24) * MB
MIN_FREE_DISK_BYTES = _env_int("MIN_FREE_DISK_MB", 2048) * MB
MIN_FREE_DISK_PERCENT = min(_env_int("MIN_FREE_DISK_PERCENT", 10), 50)


class PayloadTooLargeError(ValueError):
    pass


class StorageLimitError(Exception):
    pass


def format_bytes(size: int) -> str:
    size = max(0, int(size or 0))
    if size >= 1024 ** 3:
        return f"{size / 1024 ** 3:.1f} GB"
    if size >= MB:
        return f"{size / MB:.1f} MB"
    if size >= 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size} B"


def _directory_size(root: Path) -> int:
    if not root.exists():
        return 0
    total = 0
    for path in root.rglob("*"):
        try:
            if path.is_file() and not path.is_symlink():
                total += path.stat().st_size
        except OSError:
            continue
    return total


def user_directory(user_id: int) -> Path:
    users_root = USERS_DIR.resolve()
    candidate = (users_root / str(int(user_id))).resolve()
    candidate.relative_to(users_root)
    return candidate


def user_storage_status(user_id: int) -> dict:
    used = _directory_size(user_directory(user_id))
    limit = USER_STORAGE_LIMIT_BYTES
    return {
        "used_bytes": used,
        "limit_bytes": limit,
        "remaining_bytes": max(0, limit - used),
        "percent": round(used / limit * 100, 1) if limit else 0,
        "used": format_bytes(used),
        "limit": format_bytes(limit),
    }


def disk_status() -> dict:
    target = USERS_DIR
    target.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(target)
    reserve = max(
        MIN_FREE_DISK_BYTES,
        int(usage.total * MIN_FREE_DISK_PERCENT / 100),
    )
    return {
        "total_bytes": usage.total,
        "used_bytes": usage.used,
        "free_bytes": usage.free,
        "reserve_bytes": reserve,
        "used_percent": round(usage.used / usage.total * 100, 1) if usage.total else 0,
        "total": format_bytes(usage.total),
        "used": format_bytes(usage.used),
        "free": format_bytes(usage.free),
        "reserve": format_bytes(reserve),
    }


def ensure_request_size(length: int) -> None:
    if length < 0:
        raise ValueError("请求长度无效。")
    if length > MAX_REQUEST_BYTES:
        raise PayloadTooLargeError(
            f"单次请求不能超过 {format_bytes(MAX_REQUEST_BYTES)}。"
        )


def ensure_server_write_allowed(incoming_bytes: int = 0) -> None:
    incoming_bytes = max(0, int(incoming_bytes or 0))
    ensure_request_size(incoming_bytes)
    disk = disk_status()
    if disk["free_bytes"] - incoming_bytes < disk["reserve_bytes"]:
        raise StorageLimitError(
            f"服务器已进入磁盘保护状态，需要至少保留 {disk['reserve']} 可用空间。"
        )


def ensure_user_write_allowed(user_id: int, incoming_bytes: int = 0) -> None:
    incoming_bytes = max(0, int(incoming_bytes or 0))
    ensure_request_size(incoming_bytes)
    account = user_storage_status(user_id)
    if account["used_bytes"] + incoming_bytes > account["limit_bytes"]:
        raise StorageLimitError(
            f"当前账号存储将超过 {account['limit']} 上限，请先导出并删除不再需要的照片或聊天记录。"
        )

    ensure_server_write_allowed(incoming_bytes)


def aggregate_storage_summary() -> dict:
    USERS_DIR.mkdir(parents=True, exist_ok=True)
    user_sizes = []
    for path in USERS_DIR.iterdir():
        if not path.is_dir() or not path.name.isdigit():
            continue
        user_sizes.append(_directory_size(path))
    disk = disk_status()
    return {
        "user_count": len(user_sizes),
        "users_total_bytes": sum(user_sizes),
        "users_total": format_bytes(sum(user_sizes)),
        "largest_user_bytes": max(user_sizes, default=0),
        "largest_user": format_bytes(max(user_sizes, default=0)),
        "per_user_limit_bytes": USER_STORAGE_LIMIT_BYTES,
        "per_user_limit": format_bytes(USER_STORAGE_LIMIT_BYTES),
        "disk": disk,
        "privacy": "只汇总目录数量和字节数，不读取或返回文件内容、邮箱和用户 ID。",
    }
