"""本地 Web 应用服务器（纯标准库）。

启动后在 http://localhost:8765 提供:
- 对话界面（DeepSeek 驱动，流式）
- 知识沉淀 / 成长反思
- 可视化知识库
- 飞书推送 / 设置

运行: python app.py   （或双击 start.bat）
"""
import json
import os as _os
import secrets
import sys
import threading
import time
import traceback
import webbrowser
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

DEBUG = _os.environ.get("DEBUG", "").strip().lower() in {"1", "true", "yes", "on"}

import auth
import account_data
import chatlog
import conversation_memory
import document_ingest
import kb
import memories
import obsidian_export
import prompts
import retrieval
import storage_policy
from ds_client import DeepSeekClient, DeepSeekError
from storage import atomic_write_text

HERE = Path(__file__).resolve().parent
STATIC = HERE / "static"
PORT = int(_os.environ.get("PORT", "8765"))
HOST = _os.environ.get("HOST", "127.0.0.1")
OPEN_BROWSER = _os.environ.get("NO_BROWSER", "") == ""
COOKIE_SECURE = _os.environ.get("COOKIE_SECURE", "").strip().lower() in {"1", "true", "yes", "on"}
DISTILL_PREVIEW_TTL = 15 * 60
MAX_PENDING_DISTILLS = 1024
PERSONAL_API_KEY_HEADER = "X-DeepSeek-Api-Key"
PERSONAL_MODEL_HEADER = "X-DeepSeek-Model"
MAX_PERSONAL_API_KEY_LENGTH = 512
ALLOWED_PERSONAL_MODELS = {
    "deepseek-v4-flash",
    "deepseek-v4-pro",
}
PERSONAL_KEY_REQUIRED_PATHS = {
    "/api/chat",
    "/api/response-feedback/alternative",
    "/api/distill",
    "/api/reflect",
    "/api/review",
    "/api/chatlog/analyze",
    "/api/relation-chat",
}
_pending_distills = {}
_pending_distills_lock = threading.Lock()
USER_STORAGE_WRITE_PATHS = {
    "/api/response-feedback",
    "/api/conversation-memory",
    "/api/portrait-feedback",
    "/api/distill/apply",
    "/api/reflect",
    "/api/memories",
    "/api/gap",
    "/api/action",
    "/api/action/from-gap",
    "/api/action/from-card",
    "/api/book",
    "/api/couple",
}


def store_distill_preview(user_id: int, result: dict) -> str:
    token = secrets.token_urlsafe(24)
    now = time.time()
    with _pending_distills_lock:
        expired = [
            uid for uid, item in _pending_distills.items()
            if item["expires_at"] <= now
        ]
        for uid in expired:
            _pending_distills.pop(uid, None)
        if len(_pending_distills) >= MAX_PENDING_DISTILLS and user_id not in _pending_distills:
            oldest = min(_pending_distills, key=lambda u: _pending_distills[u]["expires_at"])
            _pending_distills.pop(oldest, None)
        _pending_distills[user_id] = {
            "token": token,
            "result": result,
            "expires_at": now + DISTILL_PREVIEW_TTL,
        }
    return token


def take_distill_preview(user_id: int, token: str):
    now = time.time()
    with _pending_distills_lock:
        item = _pending_distills.get(user_id)
        if not item or item["expires_at"] <= now:
            _pending_distills.pop(user_id, None)
            return None
        if not secrets.compare_digest(item["token"], token or ""):
            return None
        _pending_distills.pop(user_id, None)
        return item["result"]


def normalize_personal_api_key(value: str) -> str:
    """校验请求级个人 Key；只在当前请求内使用，不写日志或服务器文件。"""
    key = str(value or "").strip()
    if not key:
        return ""
    if len(key) < 16 or len(key) > MAX_PERSONAL_API_KEY_LENGTH:
        raise ValueError("个人 DeepSeek API Key 格式不正确。")
    if any(character.isspace() or ord(character) < 33 for character in key):
        raise ValueError("个人 DeepSeek API Key 不能包含空格或控制字符。")
    return key


def normalize_personal_model(value: str) -> str:
    """只允许产品明确提供的模型，防止请求头注入任意模型名。"""
    model = str(value or "").strip().lower()
    if not model:
        return ""
    if model not in ALLOWED_PERSONAL_MODELS:
        raise ValueError("不支持这个 DeepSeek 模型，请选择 Flash 或 Pro。")
    return model


def make_client(api_key_override: str = "", model_override: str = "") -> DeepSeekClient:
    cfg = kb.load_config().get("deepseek", {})
    # 站点配置仍供连接测试和站长维护使用；正式用户 AI 路由会先强制个人 Key。
    api_key = (
        normalize_personal_api_key(api_key_override)
        or auth.DEEPSEEK_API_KEY
        or cfg.get("api_key", "")
    )
    return DeepSeekClient(
        api_key=api_key,
        model=normalize_personal_model(model_override) or cfg.get("model", "deepseek-v4-flash"),
        base_url=cfg.get("base_url", "https://api.deepseek.com"),
    )


def conversation_to_text(messages: list) -> str:
    lines = []
    for m in messages:
        role = {"user": "我", "assistant": "导师"}.get(m.get("role"), m.get("role"))
        lines.append(f"{role}：{m.get('content','')}")
    return "\n\n".join(lines)


def record_product_event(event: str, user_id=None, once_per_user: bool = False) -> None:
    """分析记录不能影响主流程；数据库异常时静默跳过。"""
    try:
        auth.record_product_event(event, user_id, once_per_user)
    except Exception:
        pass


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # 静默，避免刷屏

    # ---------- 工具 ----------
    def _request_length(self) -> int:
        raw = self.headers.get("Content-Length", "0").strip()
        try:
            length = int(raw or 0)
        except ValueError as exc:
            raise ValueError("请求长度无效。") from exc
        storage_policy.ensure_request_size(length)
        return length

    def _read_json(self) -> dict:
        length = self._request_length()
        if not length:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        return json.loads(raw) if raw else {}

    def _personal_api_key(self, required: bool = False) -> str:
        key = normalize_personal_api_key(
            self.headers.get(PERSONAL_API_KEY_HEADER, "")
        )
        if required and not key:
            raise ValueError("请先填写个人 DeepSeek API Key。")
        return key

    def _personal_model(self) -> str:
        return normalize_personal_model(self.headers.get(PERSONAL_MODEL_HEADER, ""))

    def _model_client(self) -> DeepSeekClient:
        key = self._personal_api_key(required=True)
        model = self._personal_model()
        return make_client(key, model) if model else make_client(key)

    def _consume_model_quota(self, user):
        """所有正式 AI 操作统一扣一次额度，个人 Key 也不能绕过。"""
        consumed = auth.try_consume_daily(user["id"])
        if consumed["ok"]:
            return consumed
        self._send_json(
            {
                "error": f"今日额度已用完（每天 {consumed['limit']} 次），明天再来吧。",
                "usage": consumed,
            },
            status=429,
        )
        return None

    def _discard_rejected_body(self) -> None:
        """小幅超限时读完请求体，让客户端能稳定收到 413；异常大请求直接断开。"""
        try:
            remaining = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            return
        if remaining <= 0 or remaining > storage_policy.MAX_REQUEST_BYTES + 8 * storage_policy.MB:
            return
        while remaining:
            chunk = self.rfile.read(min(remaining, 64 * 1024))
            if not chunk:
                break
            remaining -= len(chunk)

    def _query_param(self, key: str) -> str:
        from urllib.parse import urlparse, parse_qs
        q = parse_qs(urlparse(self.path).query)
        vals = q.get(key)
        return vals[0] if vals else ""

    def _send_json(self, obj, status=200, extra_headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, location):
        self.send_response(302)
        self.send_header("Location", location)
        self.end_headers()

    # ---------- 登录相关 ----------
    def _cookie_token(self):
        raw = self.headers.get("Cookie", "")
        if not raw:
            return ""
        jar = SimpleCookie()
        try:
            jar.load(raw)
        except Exception:
            return ""
        m = jar.get("session")
        return m.value if m else ""

    def current_user(self):
        return auth.user_for_token(self._cookie_token())

    def _set_session_cookie(self, token):
        secure = COOKIE_SECURE or self.headers.get("X-Forwarded-Proto", "").split(",")[0].strip() == "https"
        suffix = "; Secure" if secure else ""
        return {
            "Set-Cookie": (
                f"session={token}; HttpOnly; SameSite=Lax; Path=/; "
                f"Max-Age=2592000{suffix}"
            )
        }

    def _clear_session_cookie(self):
        secure = COOKIE_SECURE or self.headers.get("X-Forwarded-Proto", "").split(",")[0].strip() == "https"
        suffix = "; Secure" if secure else ""
        return {
            "Set-Cookie": (
                f"session=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0{suffix}"
            )
        }

    def _send_file(self, path: Path, content_type: str, no_store: bool = False):
        if not path.exists():
            self.send_error(404)
            return
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        if no_store:
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_scoped_file(
        self,
        root: Path,
        name: str,
        content_type: str,
        no_store: bool = False,
    ):
        root = root.resolve()
        candidate = (root / unquote(name)).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            self.send_error(404)
            return
        self._send_file(candidate, content_type, no_store=no_store)

    def _same_origin_post(self) -> bool:
        fetch_site = self.headers.get("Sec-Fetch-Site", "").strip().lower()
        if fetch_site == "cross-site":
            return False
        origin = self.headers.get("Origin", "").strip()
        if not origin:
            return True
        parsed = urlparse(origin)
        host = self.headers.get("Host", "").strip().lower()
        return parsed.scheme in {"http", "https"} and parsed.netloc.lower() == host

    def _send_bytes(self, body: bytes, content_type: str, filename: str = ""):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    # ---------- GET ----------
    def do_GET(self):
        path = self.path.split("?")[0]

        # 登录页、隐私页和它们需要的静态资源：不登录也能访问
        if path == "/login":
            record_product_event("landing_view")
            self._send_file(HERE / "login.html", "text/html; charset=utf-8", no_store=True)
            return
        if path == "/privacy":
            self._send_file(HERE / "privacy.html", "text/html; charset=utf-8", no_store=True)
            return
        if path.startswith("/static/"):
            name = path[len("/static/"):]
            ext = name.rsplit(".", 1)[-1].lower()
            ctype = {
                "css": "text/css; charset=utf-8",
                "js": "application/javascript; charset=utf-8",
                "jpg": "image/jpeg",
                "jpeg": "image/jpeg",
                "png": "image/png",
                "webp": "image/webp",
                "gif": "image/gif",
                "svg": "image/svg+xml",
            }.get(ext, "application/octet-stream")
            self._send_scoped_file(STATIC, name, ctype)
            return

        # 其余一律要求先登录
        user = self.current_user()
        if not user:
            if path == "/":
                self._redirect("/login")
            else:
                self._send_json({"error": "未登录", "need_login": True}, status=401)
            return
        # 标记“当前用户”，数据层据此读写各自的文件夹
        auth.set_current_user(user["id"])
        kb.ensure_user_data(user)

        if path == "/":
            self._send_file(HERE / "index.html", "text/html; charset=utf-8", no_store=True)
        elif path == "/api/me":
            self._send_json({
                "id": user["id"],
                "email": user["email"],
                "is_owner": auth.is_owner(user["email"]),
                "usage": auth.get_usage(user["id"]),
                "storage": storage_policy.user_storage_status(user["id"]),
                "retrieval_enabled": kb.get_retrieval_enabled(),
                "local_data": {
                    "photos": memories.local_storage_status(),
                    "chatlogs": chatlog.local_storage_status(),
                },
            })
        elif path == "/api/config":
            cfg = kb.load_config()
            ds = cfg.get("deepseek", {})
            fs = cfg.get("feishu", {})
            self._send_json({
                "deepseek_ready": bool(auth.DEEPSEEK_API_KEY or ds.get("api_key")),
                "model": ds.get("model", ""),
                "base_url": ds.get("base_url", ""),
                "feishu_ready": bool(fs.get("webhook_url")),
                "is_owner": auth.is_owner(user["email"]),
            })
        elif path == "/api/personal-key/sync":
            self._send_json(
                auth.get_personal_key_envelope(user["id"]),
                extra_headers={"Cache-Control": "no-store"},
            )
        elif path == "/api/knowledge":
            view = self._query_param("view")
            self._send_json(kb.get_knowledge(light=(view == "light")))
        elif path == "/api/obsidian/export":
            body = obsidian_export.build_vault_zip(kb.load_data())
            self._send_bytes(body, "application/zip", f"xinyu-obsidian-vault-{kb.today()}.zip")
        elif path == "/api/account/export":
            body = account_data.build_account_export_zip(user)
            record_product_event("account_exported", user["id"], once_per_user=True)
            self._send_bytes(body, "application/zip", f"xinyu-account-data-{kb.today()}.zip")
        elif path == "/api/product-metrics":
            if not auth.is_owner(user["email"]):
                self._send_json({"error": "只有站点运营者可以查看聚合数据。"}, status=403)
            else:
                metrics = auth.get_product_metrics()
                metrics["storage"] = storage_policy.aggregate_storage_summary()
                self._send_json(metrics)
        elif path == "/api/admin/account-limits":
            if not auth.is_owner(user["email"]):
                self._send_json({"error": "只有站长可以管理账号额度。"}, status=403)
            else:
                self._send_json(auth.list_account_limits())
        elif path == "/api/conversation-memory":
            self._send_json(kb.get_conversation_memory())
        elif path == "/api/review-readiness":
            self._send_json(kb.review_readiness(kb.load_data()))
        elif path == "/api/memories":
            self._send_json(memories.get_all())
        elif path == "/api/chatlogs":
            self._send_json(chatlog.list_sessions())
        elif path == "/api/chatlog":
            sid = self._query_param("id")
            s = chatlog.get_session(sid)
            if not s:
                self._send_json({"error": "找不到这段对话。"}, status=404)
            else:
                self._send_json(s)
        elif path == "/api/chatlog/raw":
            sid = self._query_param("id")
            session = chatlog.get_session(sid)
            if not session:
                self._send_json({"error": "找不到这段对话。"}, status=404)
            elif session.get("storage_mode", "server") == "local":
                self._send_json({"error": "这段原文只保存在原来的浏览器中。"}, status=404)
            else:
                self._send_json({"id": sid, "text": chatlog.raw_text(sid)})
        elif path.startswith("/memories-photos/"):
            name = path[len("/memories-photos/"):]
            ext = name.rsplit(".", 1)[-1].lower()
            ctype = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
                     "gif": "image/gif", "webp": "image/webp"}.get(ext, "application/octet-stream")
            self._send_scoped_file(
                memories.photo_dir(),
                name,
                ctype,
                no_store=True,
            )
        else:
            self.send_error(404)

    # ---------- POST ----------
    def do_POST(self):
        path = self.path.split("?")[0]
        try:
            if not self._same_origin_post():
                self._send_json({"error": "跨站请求已被拒绝。"}, status=403)
                return
            # 注册 / 登录：不需要先登录
            if path == "/api/register":
                self._handle_register()
                return
            if path == "/api/login":
                self._handle_login()
                return

            # 其余所有接口都要求先登录
            user = self.current_user()
            if not user:
                self._send_json({"error": "请先登录", "need_login": True}, status=401)
                return
            auth.set_current_user(user["id"])
            # 必须在读取正文、限流和扣除每日次数前拦截，避免无个人 Key 的请求
            # 消耗站点公共额度或误扣用户次数。_model_client 还会再次校验。
            if path in PERSONAL_KEY_REQUIRED_PATHS:
                self._personal_api_key(required=True)
                self._personal_model()
            if path in USER_STORAGE_WRITE_PATHS:
                storage_policy.ensure_user_write_allowed(
                    user["id"],
                    self._request_length(),
                )
            kb.ensure_user_data(user)

            if path == "/api/logout":
                auth.logout(self._cookie_token())
                self._send_json({"ok": True}, extra_headers=self._clear_session_cookie())
            elif path == "/api/account/delete":
                self._handle_delete_account(user)
            elif path == "/api/document/extract":
                self._send_json(document_ingest.extract_upload(self._read_json()))
            elif path == "/api/personal-key/test":
                self._handle_personal_key_test(user)
            elif path == "/api/personal-key/sync":
                self._handle_personal_key_sync(user)
            elif path == "/api/chat":
                self._handle_chat(user)
            elif path == "/api/response-feedback":
                try:
                    self._send_json(kb.record_response_feedback(self._read_json()))
                except ValueError as e:
                    self._send_json({"error": str(e)}, status=400)
            elif path == "/api/response-feedback/alternative":
                self._handle_response_alternative(user)
            elif path == "/api/conversation-memory":
                self._send_json(kb.update_conversation_memory(self._read_json()))
            elif path == "/api/portrait-feedback":
                result = kb.record_portrait_feedback(self._read_json())
                self._send_json(result, status=200 if result.get("ok") else 400)
            elif path == "/api/distill":
                self._handle_distill(user)
            elif path == "/api/distill/apply":
                self._handle_distill_apply(user)
            elif path == "/api/reflect":
                self._handle_reflect(user, is_owner=auth.is_owner(user["email"]))
            elif path == "/api/review":
                self._handle_review(user)
            elif path == "/api/feishu-test":
                if not auth.is_owner(user["email"]):
                    self._send_json({"ok": False, "msg": "只有站长能配置飞书。"}, status=403)
                else:
                    self._handle_feishu_test()
            elif path == "/api/config":
                if not auth.is_owner(user["email"]):
                    self._send_json({"error": "只有站长能修改这些设置。"}, status=403)
                else:
                    self._handle_save_config()
            elif path == "/api/admin/account-limit":
                if not auth.is_owner(user["email"]):
                    self._send_json({"error": "只有站长可以管理账号额度。"}, status=403)
                else:
                    body = self._read_json()
                    self._send_json(auth.set_account_daily_limit(
                        body.get("user_id"),
                        body.get("daily_limit"),
                    ))
            elif path == "/api/memories":
                self._send_json(memories.add_entry(self._read_json()))
            elif path == "/api/memories/delete":
                self._send_json({"ok": memories.delete_entry(self._read_json().get("id", ""))})
            elif path == "/api/memories/localize":
                body = self._read_json()
                self._send_json(memories.localize_entry_photos(
                    body.get("id", ""),
                    body.get("local_photo_keys", []),
                ))
            elif path == "/api/chatlog/import":
                self._handle_chatlog_import(user)
            elif path == "/api/chatlog/append":
                self._handle_chatlog_append(user)
            elif path == "/api/chatlog/analyze":
                self._handle_chatlog_analyze(user)
            elif path == "/api/chatlog/delete":
                self._send_json({"ok": chatlog.delete_session(self._read_json().get("id", ""))})
            elif path == "/api/chatlog/localize":
                body = self._read_json()
                self._send_json(chatlog.localize_session(
                    body.get("id", ""),
                    body.get("local_storage_key", ""),
                ))
            elif path == "/api/relation-chat":
                self._handle_relation_chat(user)
            elif path == "/api/gap":
                b = self._read_json()
                self._send_json({"ok": kb.set_gap_status(b.get("id", ""), b.get("status", "resolved"))})
            elif path == "/api/action":
                b = self._read_json()
                if b.get("operation") == "create":
                    result = kb.create_action(b)
                    if result.get("ok"):
                        record_product_event("first_action_created", user["id"], once_per_user=True)
                else:
                    result = kb.update_action(b)
                    if result.get("ok") and b.get("operation") == "complete":
                        record_product_event("first_action_completed", user["id"], once_per_user=True)
                self._send_json(result)
            elif path == "/api/action/from-gap":
                b = self._read_json()
                result = kb.convert_gap_to_action(b.get("gap_id", ""))
                if result.get("ok"):
                    record_product_event("first_action_created", user["id"], once_per_user=True)
                self._send_json(result)
            elif path == "/api/action/from-card":
                b = self._read_json()
                result = kb.convert_card_to_action(b.get("card_id", ""))
                if result.get("ok"):
                    record_product_event("first_action_created", user["id"], once_per_user=True)
                self._send_json(result)
            elif path == "/api/book":
                b = self._read_json()
                self._send_json({"ok": kb.set_book_status(b.get("title", ""), b.get("status", "读完"))})
            elif path == "/api/couple":
                b = self._read_json()
                self._send_json(memories.set_couple(b.get("name_a", ""), b.get("name_b", ""), b.get("anniversary", "")))
            elif path == "/api/retrieval/toggle":
                b = self._read_json()
                self._send_json({"ok": kb.set_retrieval_enabled(b.get("enabled", True))})
            elif path == "/api/retrieve":
                b = self._read_json()
                q = (b.get("q") or "").strip()
                k = min(int(b.get("k", 8) or 8), 20)
                types = b.get("types") or None
                data = kb.load_data()
                index = retrieval.build_index(data)
                items = retrieval.retrieve(index, q, k=k, types=types)
                self._send_json({"ok": True, "items": items, "query": q})
            else:
                self.send_error(404)
        except DeepSeekError as e:
            self._send_json({"error": str(e)}, status=400)
        except storage_policy.PayloadTooLargeError as e:
            self._discard_rejected_body()
            self._send_json({"error": str(e)}, status=413)
        except storage_policy.StorageLimitError as e:
            self._send_json({"error": str(e)}, status=507)
        except ValueError as e:
            self._send_json({"error": str(e)}, status=400)
        except Exception:
            traceback.print_exc()
            if DEBUG:
                self._send_json({"error": f"服务器错误：{traceback.format_exc()}"}, status=500)
            else:
                self._send_json({"error": "服务器开小差了，请稍后再试。"}, status=500)

    # ---------- 账号 ----------
    def _handle_register(self):
        body = self._read_json()
        storage_policy.ensure_server_write_allowed(self._request_length())
        try:
            token = auth.register(body.get("email", ""), body.get("password", ""))
        except auth.AuthError as e:
            self._send_json({"error": str(e)}, status=400)
            return
        registered_user = auth.user_for_token(token)
        if registered_user:
            record_product_event(
                "registration_completed",
                registered_user["id"],
                once_per_user=True,
            )
        self._send_json({"ok": True}, extra_headers=self._set_session_cookie(token))

    def _handle_login(self):
        body = self._read_json()
        try:
            token = auth.login(body.get("email", ""), body.get("password", ""))
        except auth.AuthError as e:
            self._send_json({"error": str(e)}, status=400)
            return
        self._send_json({"ok": True}, extra_headers=self._set_session_cookie(token))

    def _handle_delete_account(self, user):
        body = self._read_json()
        if body.get("confirmation") != "永久删除":
            self._send_json({"error": "请输入“永久删除”以确认。"}, status=400)
            return
        password = body.get("password", "")
        if not auth.verify_password(user["id"], password):
            self._send_json({"error": "密码不正确，账号没有删除。"}, status=400)
            return

        staged = account_data.stage_user_directory_for_deletion(user["id"])
        try:
            auth.delete_account(user["id"], password)
        except Exception:
            account_data.restore_staged_user_directory(user["id"], staged)
            raise
        account_data.purge_staged_user_directory(staged)
        self._send_json(
            {"ok": True},
            extra_headers=self._clear_session_cookie(),
        )

    def _handle_personal_key_test(self, user):
        if not auth.check_rate(user["id"]):
            self._send_json({"error": "测试太频繁了，请稍等一会儿再试。"}, status=429)
            return
        key = self._personal_api_key(required=True)
        model = self._personal_model()
        client = make_client(key, model) if model else make_client(key)
        client.complete(
            [{"role": "user", "content": "这是连接测试。请只回复：连接成功"}],
            temperature=0,
        )
        self._send_json({
            "ok": True,
            "model": client.model,
            "message": "连接成功。",
        })

    def _handle_personal_key_sync(self, user):
        if not auth.check_rate(user["id"]):
            self._send_json({"error": "操作太频繁了，请稍等一会儿再试。"}, status=429)
            return
        body = self._read_json()
        operation = str(body.get("operation", "save")).strip().lower()
        if operation not in {"save", "delete"}:
            self._send_json({"error": "不支持这个个人 Key 操作。"}, status=400)
            return
        if not auth.verify_password(user["id"], body.get("password", "")):
            self._send_json({"error": "当前密码不正确，个人 Key 没有改变。"}, status=400)
            return
        if operation == "delete":
            self._send_json(auth.delete_personal_key_envelope(user["id"]))
            return
        self._send_json(
            auth.save_personal_key_envelope(user["id"], body.get("envelope"))
        )

    def _handle_chat(self, user):
        # 1) 每分钟限流：防脚本短时间狂刷
        if not auth.check_rate(user["id"]):
            self._send_json(
                {"error": f"操作太快啦，每分钟最多 {auth.RATE_PER_MIN} 条，请稍等一下再发。"},
                status=429,
            )
            return
        body = self._read_json()
        raw_messages = body.get("messages", [])
        messages = document_ingest.prepare_chat_messages(raw_messages)
        if not messages or not any(
            message["role"] == "user" and message["content"].strip()
            for message in messages
        ):
            self._send_json({"error": "请输入内容或添加一个文档。"}, status=400)
            return
        # 2) 每日额度：个人 Key 也必须服从站长设置的额度
        consumed = self._consume_model_quota(user)
        if not consumed:
            return

        data = kb.load_data()
        latest_user_text = next((
            str(message.get("content", ""))
            for message in reversed(raw_messages)
            if isinstance(message, dict) and message.get("role") == "user"
        ), "")
        memory_context = conversation_memory.runtime_context(data, latest_user_text)
        enable_retrieval = data.get("retrieval_enabled", True)
        retrieved_items = []
        retrieval_block = ""
        if enable_retrieval:
            try:
                index = retrieval.build_index(data)
                retrieved_items = retrieval.retrieve(index, latest_user_text, k=4)
                retrieval_block = retrieval.scored_context(retrieved_items)
            except Exception:
                pass
        full = prompts.build_chat_messages(messages, memory_context["prompt"], retrieved=retrieved_items, retrieval_block=retrieval_block)
        client = self._model_client()

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if retrieved_items:
            meta = json.dumps({"meta": {"retrieved": retrieved_items}}, ensure_ascii=False)
            self.wfile.write(f"data: {meta}\n\n".encode("utf-8"))
        succeeded = True
        try:
            for piece in client.stream_chat(full):
                piece_data = json.dumps({"delta": piece}, ensure_ascii=False)
                self.wfile.write(f"data: {piece_data}\n\n".encode("utf-8"))
                self.wfile.flush()
        except DeepSeekError as e:
            succeeded = False
            err = json.dumps({"error": str(e)}, ensure_ascii=False)
            self.wfile.write(f"data: {err}\n\n".encode("utf-8"))
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()
        if succeeded:
            record_product_event("first_chat_completed", user["id"], once_per_user=True)

    def _handle_response_alternative(self, user):
        if not auth.check_rate(user["id"]):
            self._send_json({"error": "操作太快了，请稍等一会儿再试。"}, status=429)
            return
        body = self._read_json()
        raw_messages = body.get("messages", [])
        messages = document_ingest.prepare_chat_messages(raw_messages)
        user_text = str(body.get("user_text", "")).strip()
        if not messages or not user_text:
            self._send_json({"error": "找不到需要重新回答的问题。"}, status=400)
            return
        consumed = self._consume_model_quota(user)
        if not consumed:
            return
        data = kb.load_data()
        memory_context = conversation_memory.runtime_context(data, user_text)
        revision = conversation_memory.revision_instruction(
            body.get("reasons") or [],
            body.get("note", ""),
        )
        messages.append({"role": "user", "content": revision})
        enable_retrieval = data.get("retrieval_enabled", True)
        alt_retrieved = []
        alt_block = ""
        if enable_retrieval:
            try:
                index = retrieval.build_index(data)
                alt_retrieved = retrieval.retrieve(index, user_text, k=4)
                alt_block = retrieval.scored_context(alt_retrieved)
            except Exception:
                pass
        full = prompts.build_chat_messages(messages, memory_context["prompt"], retrieved=alt_retrieved, retrieval_block=alt_block)
        reply = self._model_client().complete(full, temperature=0.7)
        self._send_json({
            "ok": True,
            "reply": reply,
            "scene": memory_context["scene"],
            "usage": consumed,
        })

    def _handle_distill(self, user):
        body = self._read_json()
        messages = body.get("messages", [])
        if not messages:
            self._send_json({"error": "没有可沉淀的对话内容。"}, status=400)
            return
        if not auth.check_rate(user["id"]):
            self._send_json({"error": "操作太快了，请稍等一会儿再整理。"}, status=429)
            return
        consumed = self._consume_model_quota(user)
        if not consumed:
            return
        text = conversation_to_text(messages)
        data = kb.load_data()
        ctx = kb.build_kb_context(data)
        portrait = kb.build_portrait_block(data)
        client = self._model_client()
        raw = client.complete(prompts.build_distill_messages(text, ctx, portrait), temperature=0.5)
        result = prompts.parse_distill(raw)
        result, warnings = prompts.validate_distill_result(result)
        if not result.get("has_content", True):
            self._send_json({"has_content": False, "summary": result.get("summary", ""),
                             "note": result.get("note", "这次对话偏操作性，没有特别要沉淀的。")})
            return
        if warnings and not any(v for k, v in result.items() if v and k != "meta"):
            self._send_json({"has_content": False, "error": "模型输出格式异常，请重试。",
                             "warnings": warnings}, status=400)
            return
        preview_token = store_distill_preview(user["id"], result)
        preview = {
            "summary": result.get("summary", ""),
            "cards": result.get("cards", []),
            "actions": result.get("actions", []),
            "gaps": result.get("gaps", []),
            "english_vocab": result.get("english_vocab", []),
            "note": result.get("note", ""),
            "will_update_profile": bool(result.get("thinking_style_updates")),
        }
        self._send_json({
            "has_content": True,
            "preview_token": preview_token,
            "preview": preview,
            "warnings": warnings,
            "usage": consumed,
        })

    def _handle_distill_apply(self, user):
        token = (self._read_json().get("preview_token") or "").strip()
        result = take_distill_preview(user["id"], token)
        if result is None:
            self._send_json({"error": "这份预览已失效，请重新生成。"}, status=400)
            return
        report = kb.apply_distill(result)
        report["has_content"] = True
        record_product_event("first_distill_saved", user["id"], once_per_user=True)
        self._send_json(report)

    def _handle_reflect(self, user, is_owner=False):
        body = self._read_json()
        # 只有站长能把反思推到飞书（飞书是站长自己的）；其他用户只在本地生成反思。
        do_push = bool(body.get("push", True)) and is_owner
        data = kb.load_data()
        readiness = kb.reflection_readiness(data)
        if not readiness["can_generate"]:
            self._send_json({"error": readiness["description"]}, status=400)
            return

        refs = data.get("reflections", [])
        if readiness["unchanged"] and refs:
            latest = refs[-1]
            self._send_json({
                "reflection": latest.get("data", {}),
                "text": latest.get("text", ""),
                "date": latest.get("date", ""),
                "source_stats": latest.get("source_stats", {}),
                "readiness": readiness,
                "existing": True,
                "push": {"ok": None, "msg": "知识库没有新变化，已保留上次反思。"},
            })
            return

        if not auth.check_rate(user["id"]):
            self._send_json({"error": "操作太快了，请稍等一会儿再生成反思。"}, status=429)
            return
        consumed = self._consume_model_quota(user)
        if not consumed:
            return
        ctx = kb.build_kb_context(data, max_cards=30)
        prev = refs[-1].get("text", "") if refs else ""
        client = self._model_client()
        raw = client.complete(prompts.build_reflect_messages(ctx, prev), temperature=0.5)
        result = prompts.parse_reflect(raw)
        result, warnings = prompts.validate_reflect_result(result)
        saved = kb.apply_reflect(result, readiness)
        push_result = kb.push_feishu(saved["text"]) if do_push else {"ok": None, "msg": "未推送"}
        self._send_json({"reflection": saved["data"], "text": saved["text"],
                         "date": saved["date"], "source_stats": saved.get("source_stats", {}),
                         "existing": False, "push": push_result, "warnings": warnings, "usage": consumed})

    def _handle_review(self, user):
        data = kb.load_data()
        readiness = kb.review_readiness(data)
        if not readiness["can_generate"]:
            self._send_json({"error": readiness["description"], "readiness": readiness}, status=400)
            return
        if readiness["unchanged"]:
            this_week = next((r for r in data.get("reviews", []) if r.get("week", "") == readiness["week"]), None)
            if this_week:
                self._send_json({
                    "review": this_week.get("data", {}),
                    "text": this_week.get("text", ""),
                    "week": this_week.get("week", ""),
                    "book_count": this_week.get("book_count", 0),
                    "readiness": readiness,
                    "existing": True,
                    "usage": auth.get_usage(user["id"]),
                })
                return
        if not auth.check_rate(user["id"]):
            self._send_json({"error": "操作太快了，请稍等一会儿再生成周回顾。"}, status=429)
            return
        consumed = self._consume_model_quota(user)
        if not consumed:
            return
        ctx = kb.build_kb_context(data, max_cards=30)
        prev_review = data.get("reviews", [])
        prev_text = prev_review[-1].get("text", "") if prev_review else ""
        stats_str = "、".join(f"{k}: {v}" for k, v in readiness.get("source_stats", {}).items() if v)
        client = self._model_client()
        raw = client.complete(prompts.build_review_messages(ctx, prev_text, stats_str), temperature=0.5)
        result = prompts.parse_review(raw)
        result, warnings = prompts.validate_review_result(result)
        saved = kb.apply_review(result, readiness)
        self._send_json({
            "review": saved["data"],
            "text": saved["text"],
            "week": saved["week"],
            "book_count": saved.get("book_count", 0),
            "existing": False,
            "warnings": warnings,
            "readiness": readiness,
            "usage": consumed,
        })

    def _handle_feishu_test(self):
        result = kb.push_feishu("【测试】你的个人知识体系已接通飞书 ✅ 以后的成长反思会推到这里。")
        self._send_json(result)

    # ---------- 对话分析 ----------
    def _handle_chatlog_import(self, user):
        body = self._read_json()
        text = body.get("text", "")
        if not text.strip():
            self._send_json({"error": "请粘贴或上传聊天记录文本。"}, status=400)
            return
        try:
            storage_mode = "local" if body.get("storage_mode") == "local" else "server"
            expected_write = 64 * 1024 if storage_mode == "local" else len(text.encode("utf-8"))
            storage_policy.ensure_user_write_allowed(user["id"], expected_write)
            summary = chatlog.import_session(
                body.get("name", ""),
                text,
                storage_mode=storage_mode,
                local_storage_key=body.get("local_storage_key", ""),
            )
        except ValueError as e:
            self._send_json({"error": str(e)}, status=400)
            return
        self._send_json(summary)

    def _handle_chatlog_append(self, user):
        body = self._read_json()
        sid = body.get("id", "")
        text = body.get("text", "")
        if not text.strip():
            self._send_json({"error": "请粘贴要追加的新对话内容。"}, status=400)
            return
        try:
            session = chatlog.get_session(sid)
            if not session:
                raise ValueError("找不到这段对话。")
            storage_mode = session.get("storage_mode", "server")
            expected_write = 64 * 1024 if storage_mode == "local" else len(text.encode("utf-8"))
            storage_policy.ensure_user_write_allowed(user["id"], expected_write)
            summary = chatlog.append_to_session(
                sid,
                text,
                full_text=body.get("full_text", "") if storage_mode == "local" else "",
            )
        except ValueError as e:
            self._send_json({"error": str(e)}, status=400)
            return
        self._send_json(summary)

    def _sse_start(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()

    def _sse_send(self, obj):
        data = json.dumps(obj, ensure_ascii=False)
        self.wfile.write(f"data: {data}\n\n".encode("utf-8"))
        self.wfile.flush()

    def _handle_chatlog_analyze(self, user):
        if not auth.check_rate(user["id"]):
            self._send_json({"error": f"操作太快啦，每分钟最多 {auth.RATE_PER_MIN} 次，请稍等。"}, status=429)
            return
        body = self._read_json()
        sid = body.get("id", "")
        me_name = (body.get("me_name", "") or "").strip()
        max_days = int(body.get("max_days", 0) or 0)
        swap = bool(body.get("swap", False))
        session = chatlog.get_session(sid)
        if not session:
            self._send_json({"error": "找不到这段对话。"}, status=404)
            return
        storage_policy.ensure_user_write_allowed(user["id"], 128 * 1024)

        mode = session.get("mode") or ("structured" if session.get("speakers") else "blob")
        source_text = ""
        if session.get("storage_mode", "server") == "local":
            source_text = body.get("text", "")
            if not source_text.strip():
                self._send_json({"error": "本机聊天原文缺失，请回到保存它的浏览器。"}, status=400)
                return
            if len(source_text.encode("utf-8")) > chatlog.MAX_SESSION_BYTES:
                self._send_json({"error": "本机聊天原文超过会话上限。"}, status=400)
                return
        if mode == "structured":
            # 微信导出格式：需要先选「哪个是我」，按天浓缩
            if not me_name:
                self._send_json({"error": "请先选择「哪个是我」。"}, status=400)
                return
            me_name, her_name = chatlog.names_from_session(sid, me_name)
            segments = (
                chatlog.days_for_analysis_text(source_text, me_name, max_days=max_days)
                if source_text
                else chatlog.days_for_analysis(sid, me_name, max_days=max_days)
            )
            seg_kind = "day"
        else:
            # blob：整段无昵称文本，按长度分段，说话人由模型推断
            me_name, her_name = "我", "她"
            segments = (
                chatlog.chunks_for_analysis_text(source_text)
                if source_text
                else chatlog.chunks_for_analysis(sid)
            )
            seg_kind = "chunk"

        if not segments:
            self._send_json({"error": "这段对话没有可分析的内容。"}, status=400)
            return

        needed = len(segments) + 1
        usage = auth.get_usage(user["id"])
        if usage["remaining"] < needed:
            self._send_json({
                "error": f"这段分析约需 {needed} 次模型调用（{len(segments)} 段 + 1 次汇总），今日只剩 {usage['remaining']} 次，请明天再试或缩小时间范围。",
                "quota_needed": needed,
                "quota_remaining": usage["remaining"],
                "segments": len(segments),
            }, status=429)
            return

        consumed = self._consume_model_quota(user)
        if not consumed:
            return
        client = self._model_client()
        self._sse_start()
        try:
            digests = []
            timeline = []   # 每段的情绪/主动方，供前端做时间线与主动度可视化
            total = len(segments)
            for i, seg in enumerate(segments):
                if seg_kind == "day":
                    label = seg["date"]
                    self._sse_send({"stage": "chunk", "i": i + 1, "total": total, "label": label})
                    raw = client.complete(prompts.build_daily_digest_messages(label, seg["text"]), temperature=0.4)
                else:
                    label = seg["label"]
                    self._sse_send({"stage": "chunk", "i": i + 1, "total": total, "label": label})
                    raw = client.complete(prompts.build_blob_digest_messages(label, seg["text"], swap=swap), temperature=0.4)
                d = prompts.parse_daily_digest(raw)
                digests.append(prompts.digest_to_text(label, d))
                timeline.append({
                    "label": label,
                    "mood": d.get("mood", ""),
                    "initiator": d.get("initiator", ""),
                    "her": d.get("her", ""),
                    "me": d.get("me", ""),
                    "events": d.get("events", []),
                    "frictions": d.get("frictions", []),
                    "highlights": d.get("highlights", []),
                })
            self._sse_send({"stage": "reduce", "total": total})
            digests_text = "\n\n".join(digests)
            raw = client.complete(prompts.build_relation_analyze_messages(digests_text, me_name, her_name), temperature=0.5)
            analysis = prompts.parse_relation_analysis(raw)
            analysis["timeline"] = timeline
            analysis["mode"] = mode
            chatlog.save_analysis(sid, me_name, analysis, swap=swap)
            self._sse_send({"stage": "done", "analysis": analysis, "me_name": me_name, "her_name": her_name, "mode": mode})
        except DeepSeekError as e:
            self._sse_send({"error": str(e)})
        except Exception as e:  # noqa
            self._sse_send({"error": f"分析出错：{e}"})
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()

    def _handle_relation_chat(self, user):
        if not auth.check_rate(user["id"]):
            self._send_json({"error": f"操作太快啦，每分钟最多 {auth.RATE_PER_MIN} 条，请稍等。"}, status=429)
            return
        consumed = self._consume_model_quota(user)
        if not consumed:
            return
        body = self._read_json()
        messages = body.get("messages", [])
        session = chatlog.get_session(body.get("id", ""))
        ctx = prompts.build_relation_context(session)
        full = prompts.build_relation_chat_messages(messages, ctx)
        client = self._model_client()
        self._sse_start()
        try:
            for piece in client.stream_chat(full):
                self._sse_send({"delta": piece})
        except DeepSeekError as e:
            self._sse_send({"error": str(e)})
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()

    def _handle_save_config(self):
        body = self._read_json()
        cfg = kb.load_config()
        if "deepseek" in body:
            cfg.setdefault("deepseek", {})
            for k in ("api_key", "model", "base_url"):
                if k in body["deepseek"] and body["deepseek"][k] != "":
                    cfg["deepseek"][k] = body["deepseek"][k]
        if "feishu" in body:
            cfg.setdefault("feishu", {})
            for k in ("webhook_url", "secret"):
                if k in body["feishu"]:
                    cfg["feishu"][k] = body["feishu"][k]
        atomic_write_text(kb.CONFIG_FILE, json.dumps(cfg, ensure_ascii=False, indent=2))
        self._send_json({"ok": True})


def main():
    try:
        server = ThreadingHTTPServer((HOST, PORT), Handler)
    except OSError:
        print(f"端口 {PORT} 被占用，可能应用已在运行。请打开 http://localhost:{PORT}")
        sys.exit(1)
    url = f"http://localhost:{PORT}"
    print(f"个人知识体系已启动 → {url}")
    print("关闭这个窗口即可停止。")
    if OPEN_BROWSER:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")


if __name__ == "__main__":
    main()
