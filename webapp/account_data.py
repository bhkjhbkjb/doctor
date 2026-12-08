"""账号级数据导出与删除。

导出只包含当前账号在 knowledge/users/<id>/ 下的服务端数据，不包含密码哈希、
全局模型配置，也无法读取浏览器 IndexedDB 中的照片和聊天原文。
"""

import io
import json
import secrets
import shutil
import zipfile
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
USERS_DIR = ROOT / "knowledge" / "users"


def _user_directory(user_id: int) -> Path:
    users_root = USERS_DIR.resolve()
    candidate = (users_root / str(int(user_id))).resolve()
    candidate.relative_to(users_root)
    return candidate


def build_account_export_zip(user: dict) -> bytes:
    """生成包含当前账号全部服务端文件的 ZIP 快照。"""
    user_root = _user_directory(user["id"])
    generated_at = datetime.now(timezone.utc).isoformat()
    manifest = {
        "format": "xinyu-account-export",
        "version": 1,
        "account": {"id": user["id"], "email": user.get("email", "")},
        "generated_at": generated_at,
        "scope": "当前账号的数据目录；不含密码、登录会话、全局配置、个人 API Key 加密信封和浏览器 IndexedDB 中的数据。",
    }
    readme = """# 心域账户数据导出

这个压缩包包含导出时当前账号保存在服务端的原始文件，包括知识数据，以及尚未迁移到
浏览器本机存储的回忆照片和聊天原文（如果存在）。

- `manifest.json`：导出时间和范围说明
- `原始数据/`：账号目录的原始文件，可用于备份或迁移

密码哈希、登录会话、站点级模型配置、个人 API Key 明文与加密信封不会导出。
只保存在浏览器 IndexedDB 中的照片、聊天原文，以及尚未沉淀的对话也不会出现在这里。
"""

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("README.md", readme)
        archive.writestr(
            "manifest.json",
            json.dumps(manifest, ensure_ascii=False, indent=2),
        )
        if user_root.exists():
            for path in sorted(user_root.rglob("*")):
                if not path.is_file() or path.is_symlink():
                    continue
                relative = path.relative_to(user_root)
                archive.write(path, (Path("原始数据") / relative).as_posix())
    return buffer.getvalue()


def stage_user_directory_for_deletion(user_id: int):
    """把账号目录原子移动到同级临时位置，便于账号删除失败时恢复。"""
    user_root = _user_directory(user_id)
    if not user_root.exists():
        return None
    staged = user_root.with_name(
        f".deleting-{user_root.name}-{secrets.token_hex(8)}"
    )
    user_root.replace(staged)
    return staged


def restore_staged_user_directory(user_id: int, staged) -> None:
    if not staged:
        return
    staged = Path(staged)
    user_root = _user_directory(user_id)
    if staged.exists() and not user_root.exists():
        staged.replace(user_root)


def purge_staged_user_directory(staged) -> None:
    if not staged:
        return
    staged = Path(staged).resolve()
    users_root = USERS_DIR.resolve()
    staged.relative_to(users_root)
    if not staged.name.startswith(".deleting-"):
        raise ValueError("拒绝删除非账号暂存目录。")
    if staged.exists():
        shutil.rmtree(staged)
