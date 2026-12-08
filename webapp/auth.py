"""账号 / 登录 / 每日额度 / 限流（仅用 Python 标准库 + SQLite）。

这个文件负责四件事：
1. 读取 .env 里的配置（DeepSeek key、每日上限、每分钟上限）。
2. 用一个 SQLite 小文件（knowledge/users.db）存账号和登录状态。
3. 注册 / 登录 / 登出 / 校验登录。
4. 每日额度计数（按日期自动清零）+ 每分钟限流（防脚本狂刷）。

完全不需要安装任何东西，Python 自带这些功能。
"""
import base64
import binascii
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import threading
import time
from collections import defaultdict, deque
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from threading import Lock, RLock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
KNOWLEDGE = ROOT / "knowledge"
DB_FILE = KNOWLEDGE / "users.db"
ENV_FILE = HERE / ".env"

# ---------------------------------------------------------------------------
# .env 读取（极简版，不依赖第三方库）
# ---------------------------------------------------------------------------
def load_env(path: Path = ENV_FILE) -> None:
    """把 .env 里的 KEY=VALUE 读进环境变量。已存在的系统环境变量优先，不覆盖。"""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, val)


load_env()


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip())
    except (ValueError, AttributeError):
        return default


# 这几项都来自 .env，改 .env 即可（改完重启程序生效）
DEEPSEEK_API_KEY = os.environ.get("DEEPSEEK_API_KEY", "").strip()
DAILY_LIMIT = _env_int("DAILY_LIMIT", 20)        # 每个用户每天最多多少条对话
RATE_PER_MIN = _env_int("RATE_PER_MIN", 10)      # 每个用户每分钟最多多少条对话
# 站长邮箱：用这个邮箱注册的账号是“站长”，会继承项目里原有的知识库/回忆，
# 也只有他能用飞书推送、看到管理相关设置。留空表示没有站长（所有人都从空白开始）。
OWNER_EMAIL = os.environ.get("OWNER_EMAIL", "").strip().lower()
SESSION_TTL_DAYS = int(os.environ.get("SESSION_TTL_DAYS", "30"))
SESSION_RENEW_THRESHOLD_DAYS = 15
MIN_PASSWORD_LENGTH = 8
PERSONAL_KEY_ENVELOPE_VERSION = 1
PERSONAL_KEY_KDF = "PBKDF2-SHA256"
PERSONAL_KEY_CIPHER = "AES-256-GCM"
PERSONAL_KEY_KDF_ITERATIONS = 310_000


def is_owner(email: str) -> bool:
    return bool(OWNER_EMAIL) and (email or "").strip().lower() == OWNER_EMAIL


# ---------------------------------------------------------------------------
# “当前登录用户”上下文：每个网络请求在自己的线程里跑，互不干扰。
# 数据层（kb.py / memories.py）靠它知道该读写哪个用户的文件夹。
# ---------------------------------------------------------------------------
_ctx = threading.local()


def set_current_user(user_id) -> None:
    _ctx.user_id = user_id


def current_user_id():
    return getattr(_ctx, "user_id", None)


def clear_current_user() -> None:
    _ctx.user_id = None

# ---------------------------------------------------------------------------
# 数据库
# ---------------------------------------------------------------------------
_db_lock = Lock()


@contextmanager
def _conn():
    KNOWLEDGE.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with _db_lock, _conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                email       TEXT UNIQUE NOT NULL,
                salt        TEXT NOT NULL,
                pwd_hash    TEXT NOT NULL,
                created_at  TEXT NOT NULL,
                daily_limit INTEGER
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token       TEXT PRIMARY KEY,
                user_id     INTEGER NOT NULL,
                created_at  TEXT NOT NULL,
                expires_at  TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS usage (
                user_id     INTEGER NOT NULL,
                day         TEXT NOT NULL,
                count       INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, day)
            );
            CREATE TABLE IF NOT EXISTS product_daily_metrics (
                day         TEXT NOT NULL,
                event       TEXT NOT NULL,
                count       INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (day, event)
            );
            CREATE TABLE IF NOT EXISTS user_milestones (
                user_id     INTEGER NOT NULL,
                event       TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                PRIMARY KEY (user_id, event)
            );
            CREATE TABLE IF NOT EXISTS personal_key_envelopes (
                user_id     INTEGER PRIMARY KEY,
                version     INTEGER NOT NULL,
                kdf         TEXT NOT NULL,
                iterations  INTEGER NOT NULL,
                cipher      TEXT NOT NULL,
                salt        TEXT NOT NULL,
                iv          TEXT NOT NULL,
                ciphertext  TEXT NOT NULL,
                updated_at  TEXT NOT NULL
            );
            """
        )
        columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(users)").fetchall()
        }
        if "daily_limit" not in columns:
            conn.execute("ALTER TABLE users ADD COLUMN daily_limit INTEGER")
        session_columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(sessions)").fetchall()
        }
        if "expires_at" not in session_columns:
            conn.execute("ALTER TABLE sessions ADD COLUMN expires_at TEXT NOT NULL DEFAULT '2099-12-31T23:59:59+00:00'")


# ---------------------------------------------------------------------------
# 密码：加盐 + PBKDF2 哈希（不存明文）
# ---------------------------------------------------------------------------
def _hash_password(password: str, salt: str) -> str:
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 200_000)
    return dk.hex()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class AuthError(Exception):
    """注册/登录相关的、可以直接展示给用户的错误。"""


# ---------------------------------------------------------------------------
# 注册 / 登录 / 登出
# ---------------------------------------------------------------------------
def register(email: str, password: str) -> str:
    email = (email or "").strip().lower()
    password = password or ""
    if not EMAIL_RE.match(email):
        raise AuthError("邮箱格式不对，请检查一下。")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise AuthError(f"密码太短了，至少 {MIN_PASSWORD_LENGTH} 位。")
    salt = secrets.token_hex(16)
    pwd_hash = _hash_password(password, salt)
    with _db_lock, _conn() as conn:
        exists = conn.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone()
        if exists:
            raise AuthError("这个邮箱已经注册过了，直接登录吧。")
        conn.execute(
            "INSERT INTO users (email, salt, pwd_hash, created_at) VALUES (?,?,?,?)",
            (email, salt, pwd_hash, _now()),
        )
    return login(email, password)


def login(email: str, password: str) -> str:
    """成功返回一个会话 token；失败抛 AuthError。"""
    email = (email or "").strip().lower()
    password = password or ""
    with _db_lock, _conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        if not row or not hmac.compare_digest(_hash_password(password, row["salt"]), row["pwd_hash"]):
            raise AuthError("邮箱或密码不对。")
        token = secrets.token_urlsafe(32)
        expires_at = (datetime.now(timezone.utc) + timedelta(days=SESSION_TTL_DAYS)).isoformat()
        conn.execute(
            "INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES (?,?,?,?)",
            (token, row["id"], _now(), expires_at),
        )
        conn.execute("DELETE FROM sessions WHERE expires_at < ?", (_now(),))
    return token


def logout(token: str) -> None:
    if not token:
        return
    with _db_lock, _conn() as conn:
        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))


def user_for_token(token: str):
    """根据会话 token 返回用户 dict（{id, email}），无效返回 None。
    支持滑动续期：剩余有效期不足一半时自动延长。"""
    if not token:
        return None
    with _db_lock, _conn() as conn:
        row = conn.execute(
            "SELECT u.id AS id, u.email AS email, s.expires_at AS expires_at "
            "FROM sessions s JOIN users u ON u.id = s.user_id "
            "WHERE s.token = ? AND s.expires_at > ?",
            (token, _now()),
        ).fetchone()
        if not row:
            return None
        try:
            remaining = datetime.fromisoformat(row["expires_at"]) - datetime.now(timezone.utc)
            if remaining < timedelta(days=SESSION_RENEW_THRESHOLD_DAYS):
                new_expires = (datetime.now(timezone.utc) + timedelta(days=SESSION_TTL_DAYS)).isoformat()
                conn.execute("UPDATE sessions SET expires_at = ? WHERE token = ?",
                             (new_expires, token))
        except (ValueError, TypeError):
            pass
    return {"id": row["id"], "email": row["email"]}


def verify_password(user_id: int, password: str) -> bool:
    """校验当前账号密码，不改变账号或会话状态。"""
    with _db_lock, _conn() as conn:
        row = conn.execute(
            "SELECT salt, pwd_hash FROM users WHERE id = ?",
            (int(user_id),),
        ).fetchone()
    return bool(
        row
        and hmac.compare_digest(
            _hash_password(password or "", row["salt"]),
            row["pwd_hash"],
        )
    )


def _decode_envelope_field(value, field: str, expected_size=None, min_size=None, max_size=None) -> str:
    """校验密文信封中的 Base64 字段；服务器不尝试解密内容。"""
    if not isinstance(value, str) or not value or len(value) > 4096:
        raise ValueError(f"个人 Key 加密数据的 {field} 无效。")
    try:
        raw = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError(f"个人 Key 加密数据的 {field} 无效。") from exc
    if expected_size is not None and len(raw) != expected_size:
        raise ValueError(f"个人 Key 加密数据的 {field} 长度无效。")
    if min_size is not None and len(raw) < min_size:
        raise ValueError(f"个人 Key 加密数据的 {field} 太短。")
    if max_size is not None and len(raw) > max_size:
        raise ValueError(f"个人 Key 加密数据的 {field} 太长。")
    return value


def validate_personal_key_envelope(envelope) -> dict:
    """只接受当前浏览器协议产生的固定格式，避免把该表变成任意数据仓库。"""
    if not isinstance(envelope, dict):
        raise ValueError("个人 Key 加密数据格式无效。")
    try:
        version = int(envelope.get("version"))
        iterations = int(envelope.get("iterations"))
    except (TypeError, ValueError) as exc:
        raise ValueError("个人 Key 加密参数无效。") from exc
    if version != PERSONAL_KEY_ENVELOPE_VERSION:
        raise ValueError("不支持这份个人 Key 加密数据的版本。")
    if envelope.get("kdf") != PERSONAL_KEY_KDF:
        raise ValueError("个人 Key 密钥派生算法无效。")
    if envelope.get("cipher") != PERSONAL_KEY_CIPHER:
        raise ValueError("个人 Key 加密算法无效。")
    if iterations != PERSONAL_KEY_KDF_ITERATIONS:
        raise ValueError("个人 Key 加密强度参数无效。")
    return {
        "version": version,
        "kdf": PERSONAL_KEY_KDF,
        "iterations": iterations,
        "cipher": PERSONAL_KEY_CIPHER,
        "salt": _decode_envelope_field(envelope.get("salt"), "salt", expected_size=16),
        "iv": _decode_envelope_field(envelope.get("iv"), "iv", expected_size=12),
        # AES-GCM 至少包含 16 字节认证标签；Key 本身限制为 512 字符。
        "ciphertext": _decode_envelope_field(
            envelope.get("ciphertext"),
            "ciphertext",
            min_size=17,
            max_size=1024,
        ),
    }


def get_personal_key_envelope(user_id: int) -> dict:
    with _db_lock, _conn() as conn:
        row = conn.execute(
            "SELECT version, kdf, iterations, cipher, salt, iv, ciphertext, updated_at "
            "FROM personal_key_envelopes WHERE user_id = ?",
            (int(user_id),),
        ).fetchone()
    if not row:
        return {"configured": False, "envelope": None, "updated_at": ""}
    envelope = {
        "version": int(row["version"]),
        "kdf": row["kdf"],
        "iterations": int(row["iterations"]),
        "cipher": row["cipher"],
        "salt": row["salt"],
        "iv": row["iv"],
        "ciphertext": row["ciphertext"],
    }
    return {
        "configured": True,
        "envelope": envelope,
        "updated_at": row["updated_at"],
    }


def save_personal_key_envelope(user_id: int, envelope) -> dict:
    clean = validate_personal_key_envelope(envelope)
    updated_at = _now()
    with _db_lock, _conn() as conn:
        exists = conn.execute("SELECT 1 FROM users WHERE id = ?", (int(user_id),)).fetchone()
        if not exists:
            raise ValueError("找不到当前账号。")
        conn.execute(
            """
            INSERT INTO personal_key_envelopes
                (user_id, version, kdf, iterations, cipher, salt, iv, ciphertext, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?)
            ON CONFLICT(user_id) DO UPDATE SET
                version=excluded.version, kdf=excluded.kdf,
                iterations=excluded.iterations, cipher=excluded.cipher,
                salt=excluded.salt, iv=excluded.iv,
                ciphertext=excluded.ciphertext, updated_at=excluded.updated_at
            """,
            (
                int(user_id), clean["version"], clean["kdf"], clean["iterations"],
                clean["cipher"], clean["salt"], clean["iv"], clean["ciphertext"], updated_at,
            ),
        )
    return {"ok": True, "configured": True, "updated_at": updated_at}


def delete_personal_key_envelope(user_id: int) -> dict:
    with _db_lock, _conn() as conn:
        conn.execute("DELETE FROM personal_key_envelopes WHERE user_id = ?", (int(user_id),))
    return {"ok": True, "configured": False, "updated_at": ""}


def delete_account(user_id: int, password: str) -> None:
    """永久删除账号、全部会话和额度记录。账号文件由调用方单独清理。"""
    user_id = int(user_id)
    with _db_lock, _conn() as conn:
        row = conn.execute(
            "SELECT salt, pwd_hash FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
        if not row or not hmac.compare_digest(
            _hash_password(password or "", row["salt"]),
            row["pwd_hash"],
        ):
            raise AuthError("密码不正确，账号没有删除。")
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM usage WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM user_milestones WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM personal_key_envelopes WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))


PRODUCT_EVENTS = {
    "landing_view",
    "registration_completed",
    "first_chat_completed",
    "first_distill_saved",
    "first_action_created",
    "first_action_completed",
    "account_exported",
    "weekly_review_generated",
}

FUNNEL_EVENTS = (
    ("registration_completed", "完成注册"),
    ("first_chat_completed", "完成首次对话"),
    ("first_distill_saved", "确认首次沉淀"),
    ("first_action_completed", "完成首次行动"),
)


def record_product_event(event: str, user_id=None, once_per_user: bool = False) -> bool:
    """记录无正文产品事件；里程碑可按账号终身去重。"""
    if event not in PRODUCT_EVENTS:
        raise ValueError("不支持的产品事件。")
    if once_per_user and user_id is None:
        raise ValueError("按账号去重的事件必须提供 user_id。")

    with _db_lock, _conn() as conn:
        if once_per_user:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO user_milestones (user_id, event, occurred_at) "
                "VALUES (?,?,?)",
                (int(user_id), event, _now()),
            )
            if cursor.rowcount == 0:
                return False
        conn.execute(
            "INSERT INTO product_daily_metrics (day, event, count) VALUES (?,?,1) "
            "ON CONFLICT(day, event) DO UPDATE SET count = count + 1",
            (_today(), event),
        )
    return True


def get_product_metrics(days: int = 14) -> dict:
    """返回匿名聚合事件，不返回用户 ID、邮箱或任何正文。"""
    days = max(1, min(int(days or 14), 90))
    since = date.today() - timedelta(days=days - 1)
    with _db_lock, _conn() as conn:
        total_rows = conn.execute(
            "SELECT event, SUM(count) AS count FROM product_daily_metrics GROUP BY event"
        ).fetchall()
        first_row = conn.execute(
            "SELECT MIN(day) AS first_day FROM product_daily_metrics"
        ).fetchone()
        daily_rows = conn.execute(
            "SELECT day, event, count FROM product_daily_metrics "
            "WHERE day >= ? ORDER BY day ASC",
            (since.isoformat(),),
        ).fetchall()

    totals = {row["event"]: int(row["count"] or 0) for row in total_rows}
    funnel = []
    previous = None
    for event, label in FUNNEL_EVENTS:
        count = totals.get(event, 0)
        conversion = None if previous in (None, 0) else round(count / previous * 100, 1)
        funnel.append({
            "event": event,
            "label": label,
            "count": count,
            "from_previous": conversion,
        })
        previous = count

    daily = {}
    for row in daily_rows:
        daily.setdefault(row["day"], {})[row["event"]] = int(row["count"])
    return {
        "days": days,
        "tracking_since": first_row["first_day"] or _today(),
        "landing_views": totals.get("landing_view", 0),
        "account_exports": totals.get("account_exported", 0),
        "funnel": funnel,
        "daily": [{"date": day, "events": events} for day, events in daily.items()],
        "privacy": "只包含事件名称、日期和聚合数量，不含正文、邮箱、搜索词或 IP。",
    }


# ---------------------------------------------------------------------------
# 每日额度（按日期记，自动清零）
# ---------------------------------------------------------------------------
def _today() -> str:
    return date.today().isoformat()


def get_usage(user_id: int) -> dict:
    """返回今天已用、上限、剩余。"""
    today = _today()
    with _db_lock, _conn() as conn:
        row = conn.execute(
            """
            SELECT u.daily_limit, COALESCE(x.count, 0) AS count
            FROM users u
            LEFT JOIN usage x ON x.user_id = u.id AND x.day = ?
            WHERE u.id = ?
            """,
            (today, int(user_id)),
        ).fetchone()
    used = int(row["count"] or 0) if row else 0
    limit = int(row["daily_limit"]) if row and row["daily_limit"] is not None else DAILY_LIMIT
    return {"used": used, "limit": limit, "remaining": max(0, limit - used)}


def try_consume_daily(user_id: int) -> dict:
    """想发一条对话时调用：没超上限就 +1 并返回 {ok: True, ...}；
    超了返回 {ok: False, ...}。按日期分行存，新的一天自动从 0 开始。"""
    today = _today()
    with _db_lock, _conn() as conn:
        row = conn.execute(
            """
            SELECT u.daily_limit, COALESCE(x.count, 0) AS count,
                   CASE WHEN x.user_id IS NULL THEN 0 ELSE 1 END AS has_usage
            FROM users u
            LEFT JOIN usage x ON x.user_id = u.id AND x.day = ?
            WHERE u.id = ?
            """,
            (today, int(user_id)),
        ).fetchone()
        if not row:
            return {"ok": False, "used": 0, "limit": 0, "remaining": 0}
        used = int(row["count"] or 0)
        limit = int(row["daily_limit"]) if row["daily_limit"] is not None else DAILY_LIMIT
        if used >= limit:
            return {"ok": False, "used": used, "limit": limit, "remaining": 0}
        if row["has_usage"]:
            conn.execute(
                "UPDATE usage SET count = count + 1 WHERE user_id = ? AND day = ?",
                (int(user_id), today),
            )
        else:
            conn.execute(
                "INSERT INTO usage (user_id, day, count) VALUES (?,?,1)",
                (int(user_id), today),
            )
        used += 1
    return {"ok": True, "used": used, "limit": limit, "remaining": max(0, limit - used)}


def list_account_limits() -> dict:
    """仅供站长配额管理：返回账号身份和用量，不读取任何用户正文。"""
    today = _today()
    with _db_lock, _conn() as conn:
        rows = conn.execute(
            """
            SELECT u.id, u.email, u.created_at, u.daily_limit,
                   COALESCE(x.count, 0) AS used
            FROM users u
            LEFT JOIN usage x ON x.user_id = u.id AND x.day = ?
            ORDER BY u.created_at ASC, u.id ASC
            """,
            (today,),
        ).fetchall()
    return {
        "day": today,
        "default_limit": DAILY_LIMIT,
        "accounts": [
            {
                "id": int(row["id"]),
                "email": row["email"],
                "created_at": row["created_at"],
                "used": int(row["used"] or 0),
                "limit": (
                    int(row["daily_limit"])
                    if row["daily_limit"] is not None
                    else DAILY_LIMIT
                ),
                "custom": row["daily_limit"] is not None,
            }
            for row in rows
        ],
        "privacy": "仅用于配额管理，包含邮箱、注册时间、今日用量和上限；不读取对话、卡片或文件内容。",
    }


def set_account_daily_limit(user_id: int, value) -> dict:
    """设置 0—1000 的账号每日上限；None/空字符串恢复站点默认值。"""
    try:
        user_id = int(user_id)
    except (TypeError, ValueError) as exc:
        raise ValueError("账号 ID 无效。") from exc
    if value is None or value == "":
        daily_limit = None
    else:
        try:
            daily_limit = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("每日上限必须是整数。") from exc
        if daily_limit < 0 or daily_limit > 1000:
            raise ValueError("每日上限必须在 0 到 1000 之间。")
    with _db_lock, _conn() as conn:
        cursor = conn.execute(
            "UPDATE users SET daily_limit = ? WHERE id = ?",
            (daily_limit, user_id),
        )
        if cursor.rowcount == 0:
            raise ValueError("找不到这个账号。")
    usage = get_usage(user_id)
    return {
        "id": user_id,
        "limit": usage["limit"],
        "used": usage["used"],
        "remaining": usage["remaining"],
        "custom": daily_limit is not None,
    }


# ---------------------------------------------------------------------------
# 每分钟限流（放内存里即可，重启清空，正合适）
# ---------------------------------------------------------------------------
_rate_lock = Lock()
_rate_hits: dict = defaultdict(deque)  # user_id -> 最近一分钟内的请求时间戳


def check_rate(user_id: int) -> bool:
    """一分钟内没超过 RATE_PER_MIN 就记一笔并返回 True；否则返回 False。"""
    now = time.time()
    window = 60.0
    with _rate_lock:
        hits = _rate_hits[user_id]
        while hits and now - hits[0] > window:
            hits.popleft()
        if len(hits) >= RATE_PER_MIN:
            return False
        hits.append(now)
        return True


init_db()
