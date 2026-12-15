import asyncio
import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid as uuid_lib
from html import escape
from typing import Any
from urllib.parse import urljoin

import httpx
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("shop_bot")

# ------------------------------------------------------------------
# تنظیمات (از متغیرهای محیطی خونده می‌شه)
# ------------------------------------------------------------------
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()


def _parse_admin_ids(raw: str) -> list[int]:
    out: list[int] = []
    for part in raw.replace(" ", "").split(","):
        if part.isdigit():
            out.append(int(part))
    return out


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(float(raw))
    except ValueError:
        log.warning("Invalid integer for %s=%r; using default %s", name, raw, default)
        return default


ADMIN_IDS: list[int] = _parse_admin_ids(os.getenv("ADMIN_IDS", ""))
PRICE_PER_GB = _env_int("PRICE_PER_GB", 1500)
MIN_TOPUP = _env_int("MIN_TOPUP", 10000)
CARD_NUMBER = os.getenv("CARD_NUMBER", "0000-0000-0000-0000")
CARD_HOLDER = os.getenv("CARD_HOLDER", "نام صاحب کارت")
SUPPORT_USERNAME = os.getenv("SUPPORT_USERNAME", "@support")
DB_PATH = os.getenv("DB_PATH", "bot.db")

PANEL_BASE_URL = os.getenv("PANEL_BASE_URL", "").strip().rstrip("/")
PANEL_USERNAME = os.getenv("PANEL_USERNAME", "").strip()
PANEL_PASSWORD = os.getenv("PANEL_PASSWORD", "").strip()
PANEL_API_TOKEN = os.getenv("PANEL_API_TOKEN", "").strip()
PANEL_VERIFY_SSL = os.getenv("PANEL_VERIFY_SSL", "1").strip() not in ("0", "false", "False")

# مسیرهای اختیاری API پنل (بعد از دیدن مستندات با /panel_docs اینجا ست کن).
# در مسیرهای تمدید/جستجو، {uid} با شناسه سرویس جایگزین می‌شود.
PANEL_CREATE_PATH = os.getenv("PANEL_CREATE_PATH", "").strip()
PANEL_CREATE_METHOD = (os.getenv("PANEL_CREATE_METHOD", "POST") or "POST").strip().upper()
PANEL_RENEW_PATH = os.getenv("PANEL_RENEW_PATH", "").strip()
PANEL_RENEW_METHOD = (os.getenv("PANEL_RENEW_METHOD", "PUT") or "PUT").strip().upper()
PANEL_LOOKUP_PATH = os.getenv("PANEL_LOOKUP_PATH", "").strip()


def _env_json_dict(name: str) -> dict[str, Any]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return {}
    try:
        val = json.loads(raw)
    except ValueError:
        log.warning("%s is not valid JSON; ignoring it.", name)
        return {}
    return val if isinstance(val, dict) else {}


# فیلدهای اضافه که به بدنه درخواست ساخت/تمدید اضافه می‌شوند، مثل {"inbound_id": 2}
PANEL_EXTRA_PAYLOAD: dict[str, Any] = _env_json_dict("PANEL_EXTRA_PAYLOAD")

# ------------------------------------------------------------------
# توابع کمکی
# ------------------------------------------------------------------
_DB_LOCK = threading.RLock()


def _esc(value: Any) -> str:
    return escape(str(value if value is not None else ""), quote=False)


def _to_pos_int(value: Any) -> int | None:
    try:
        if value is None or isinstance(value, bool):
            return None
        n = int(str(value).strip())
        return n if n > 0 else None
    except (ValueError, TypeError):
        return None


def _to_non_neg_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or isinstance(value, bool):
            return default
        n = int(float(str(value).strip()))
        return n if n >= 0 else default
    except (ValueError, TypeError):
        return default


def _user_display_name(user: Any) -> str:
    name = " ".join(
        p for p in (getattr(user, "first_name", "") or "", getattr(user, "last_name", "") or "") if p
    ).strip()
    return name or (getattr(user, "username", "") or "") or str(getattr(user, "id", ""))


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def _format_time_limit(days: int) -> str:
    return "نامحدود" if days <= 0 else f"{days} روز"


def _format_user_limit() -> str:
    return "بدون محدودیت"


def _reset_user_flow(context: ContextTypes.DEFAULT_TYPE) -> None:
    for key in (
        "state",
        "gb_digits",
        "gb_mode",
        "gb_target_uid",
        "topup_amount",
        "active_order_id",
    ):
        context.user_data.pop(key, None)


def _register_uid_ref(context: ContextTypes.DEFAULT_TYPE, uid: str) -> str:
    refs: dict[str, str] = context.user_data.setdefault("uid_refs", {})
    for token, value in refs.items():
        if value == uid:
            return token
    token = uuid_lib.uuid4().hex[:10]
    refs[token] = uid
    if len(refs) > 50:
        for old in list(refs.keys())[:-50]:
            refs.pop(old, None)
    return token


def _lookup_uid_ref(context: ContextTypes.DEFAULT_TYPE, user_id: int, token: str) -> str:
    refs: dict[str, str] = context.user_data.get("uid_refs") or {}
    full_uid = refs.get(token, "")
    if not full_uid:
        return ""
    return full_uid if resolve_user_service_uid(user_id, full_uid) else ""


# ------------------------------------------------------------------
# دیتابیس (SQLite)
# ------------------------------------------------------------------
def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def init_db() -> None:
    with _DB_LOCK:
        conn = _connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT DEFAULT '',
                    name TEXT DEFAULT '',
                    balance INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS plans (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    days INTEGER NOT NULL DEFAULT 0,
                    gb INTEGER NOT NULL DEFAULT 1,
                    price INTEGER NOT NULL DEFAULT 0,
                    active INTEGER NOT NULL DEFAULT 1
                );

                CREATE TABLE IF NOT EXISTS orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    plan_id INTEGER NOT NULL DEFAULT 0,
                    plan_name TEXT NOT NULL DEFAULT '',
                    gb INTEGER NOT NULL DEFAULT 0,
                    days INTEGER NOT NULL DEFAULT 0,
                    amount INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'awaiting_receipt',
                    mode TEXT NOT NULL DEFAULT 'new',
                    target_panel_uid TEXT DEFAULT '',
                    receipt_file_id TEXT DEFAULT '',
                    config_link TEXT DEFAULT '',
                    panel_uid TEXT DEFAULT '',
                    created_at INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS topups (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    amount INTEGER NOT NULL DEFAULT 0,
                    receipt_file_id TEXT DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS services (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    panel_uid TEXT NOT NULL,
                    service_name TEXT NOT NULL DEFAULT '',
                    config_link TEXT DEFAULT '',
                    created_at INTEGER NOT NULL DEFAULT 0
                );

                CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id);
                CREATE INDEX IF NOT EXISTS idx_services_user ON services(user_id);
                """
            )
            conn.commit()
        finally:
            conn.close()


def ensure_user(user_id: int, username: str, name: str) -> None:
    with _DB_LOCK:
        conn = _connect()
        try:
            conn.execute(
                "INSERT OR IGNORE INTO users (user_id, username, name, balance, created_at) "
                "VALUES (?, ?, ?, 0, ?)",
                (user_id, username or "", name or "", int(time.time())),
            )
            conn.execute(
                "UPDATE users SET username = ?, name = ? WHERE user_id = ?",
                (username or "", name or "", user_id),
            )
            conn.commit()
        finally:
            conn.close()


def get_wallet_balance(user_id: int) -> int:
    with _DB_LOCK:
        conn = _connect()
        try:
            row = conn.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,)).fetchone()
            return int(row["balance"]) if row else 0
        finally:
            conn.close()


def adjust_wallet_balance(user_id: int, delta: int) -> bool:
    """اگه موجودی بعد از تغییر منفی بشه، هیچ تغییری اعمال نمی‌شه و False برمی‌گرده."""
    with _DB_LOCK:
        conn = _connect()
        try:
            cur = conn.execute(
                "UPDATE users SET balance = balance + ? WHERE user_id = ? AND balance + ? >= 0",
                (int(delta), user_id, int(delta)),
            )
            conn.commit()
            return cur.rowcount == 1
        finally:
            conn.close()


# ---------------------------- پلن‌ها ----------------------------
def list_active_plans() -> list[dict[str, Any]]:
    with _DB_LOCK:
        conn = _connect()
        try:
            rows = conn.execute("SELECT * FROM plans WHERE active = 1 ORDER BY price ASC, id ASC").fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def get_plan(plan_id: int) -> dict[str, Any] | None:
    with _DB_LOCK:
        conn = _connect()
        try:
            return _row(conn.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone())
        finally:
            conn.close()


# ---------------------------- سفارش‌ها ----------------------------
def create_order(user_id: int, plan_data: dict[str, Any], mode: str = "new", target_panel_uid: str = "") -> int:
    with _DB_LOCK:
        conn = _connect()
        try:
            cur = conn.execute(
                "INSERT INTO orders (user_id, plan_id, plan_name, gb, days, amount, status, mode, "
                "target_panel_uid, created_at) VALUES (?, ?, ?, ?, ?, ?, 'awaiting_receipt', ?, ?, ?)",
                (
                    user_id,
                    _to_non_neg_int(plan_data.get("id"), 0),
                    str(plan_data.get("name") or "سرویس"),
                    _to_non_neg_int(plan_data.get("gb"), 0),
                    _to_non_neg_int(plan_data.get("days"), 0),
                    _to_non_neg_int(plan_data.get("price"), 0),
                    mode,
                    target_panel_uid or "",
                    int(time.time()),
                ),
            )
            conn.commit()
            return int(cur.lastrowid)
        finally:
            conn.close()


def get_order(order_id: int) -> dict[str, Any] | None:
    with _DB_LOCK:
        conn = _connect()
        try:
            return _row(conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone())
        finally:
            conn.close()


def attach_order_receipt(order_id: int, file_id: str) -> bool:
    with _DB_LOCK:
        conn = _connect()
        try:
            cur = conn.execute(
                "UPDATE orders SET receipt_file_id = ?, status = 'pending_review' "
                "WHERE id = ? AND status IN ('awaiting_receipt', 'pending_review')",
                (file_id, order_id),
            )
            conn.commit()
            return cur.rowcount == 1
        finally:
            conn.close()


def reject_order_if_pending(order_id: int) -> bool:
    with _DB_LOCK:
        conn = _connect()
        try:
            cur = conn.execute(
                "UPDATE orders SET status = 'rejected' "
                "WHERE id = ? AND status IN ('awaiting_receipt', 'pending_review')",
                (order_id,),
            )
            conn.commit()
            return cur.rowcount == 1
        finally:
            conn.close()


def complete_order(order_id: int, link: str, panel_uid: str, service_name: str, mode: str = "new") -> bool:
    with _DB_LOCK:
        conn = _connect()
        try:
            order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
            if not order:
                return False
            cur = conn.execute(
                "UPDATE orders SET status = 'completed', config_link = ?, panel_uid = ? "
                "WHERE id = ? AND status IN ('awaiting_receipt', 'pending_review')",
                (link or "", panel_uid or "", order_id),
            )
            if cur.rowcount != 1:
                conn.rollback()
                return False

            user_id = int(order["user_id"])
            target = str(order["target_panel_uid"] or "")
            updated = 0
            if mode == "renew" and target:
                cur2 = conn.execute(
                    "UPDATE services SET service_name = ?, "
                    "config_link = CASE WHEN ? != '' THEN ? ELSE config_link END "
                    "WHERE user_id = ? AND panel_uid = ?",
                    (service_name, link or "", link or "", user_id, target),
                )
                updated = cur2.rowcount
            if updated == 0:
                conn.execute(
                    "INSERT INTO services (user_id, panel_uid, service_name, config_link, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (user_id, panel_uid or target, service_name, link or "", int(time.time())),
                )
            conn.commit()
            return True
        except sqlite3.Error:
            conn.rollback()
            log.exception("complete_order failed for order %s", order_id)
            return False
        finally:
            conn.close()


# ---------------------------- شارژ کیف پول ----------------------------
def create_topup(user_id: int, amount: int, file_id: str) -> int:
    with _DB_LOCK:
        conn = _connect()
        try:
            cur = conn.execute(
                "INSERT INTO topups (user_id, amount, receipt_file_id, status, created_at) "
                "VALUES (?, ?, ?, 'pending', ?)",
                (user_id, int(amount), file_id, int(time.time())),
            )
            conn.commit()
            return int(cur.lastrowid)
        finally:
            conn.close()


def get_topup(topup_id: int) -> dict[str, Any] | None:
    with _DB_LOCK:
        conn = _connect()
        try:
            return _row(conn.execute("SELECT * FROM topups WHERE id = ?", (topup_id,)).fetchone())
        finally:
            conn.close()


def transition_topup_status(topup_id: int, new_status: str) -> bool:
    """فقط از وضعیت pending به وضعیت جدید می‌ره؛ از تایید دوباره (و شارژ دوباره) جلوگیری می‌کنه."""
    with _DB_LOCK:
        conn = _connect()
        try:
            cur = conn.execute(
                "UPDATE topups SET status = ? WHERE id = ? AND status = 'pending'",
                (new_status, topup_id),
            )
            conn.commit()
            return cur.rowcount == 1
        finally:
            conn.close()


# ---------------------------- سرویس‌ها ----------------------------
def list_user_services(user_id: int) -> list[dict[str, Any]]:
    with _DB_LOCK:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT * FROM services WHERE user_id = ? ORDER BY id DESC", (user_id,)
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def resolve_user_service_uid(user_id: int, panel_uid: str) -> str:
    """اگه سرویس مال همین کاربر باشه شناسه رو برمی‌گردونه، وگرنه رشته خالی."""
    if not panel_uid:
        return ""
    with _DB_LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT panel_uid FROM services WHERE user_id = ? AND panel_uid = ? LIMIT 1",
                (user_id, panel_uid),
            ).fetchone()
            return str(row["panel_uid"]) if row else ""
        finally:
            conn.close()


# ------------------------------------------------------------------
# اتصال به پنل
# ------------------------------------------------------------------
_PANEL_TOKEN_CACHE: dict[str, Any] = {"token": "", "ts": 0.0}

_LINK_PREFIXES = (
    "http://",
    "https://",
    "vless://",
    "vmess://",
    "trojan://",
    "ss://",
    "ssr://",
    "tuic://",
    "hysteria://",
    "hysteria2://",
    "hy2://",
    "wireguard://",
)

_LINK_KEYS = (
    "subscription_url",
    "sub_url",
    "sub_link",
    "subscription_link",
    "subscription",
    "sub",
    "link",
    "vless_link",
    "vmess_link",
    "trojan_link",
    "config_link",
    "config_url",
    "config",
    "url",
    "uri",
)


def _parse_token(data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    tok = data.get("access_token") or data.get("token")
    if not tok and isinstance(data.get("data"), dict):
        tok = data["data"].get("access_token") or data["data"].get("token")
    return str(tok or "").strip()


async def _panel_login(client: httpx.AsyncClient) -> str:
    if PANEL_API_TOKEN:
        return PANEL_API_TOKEN
    if not (PANEL_USERNAME and PANEL_PASSWORD):
        return ""
    now = time.time()
    if _PANEL_TOKEN_CACHE["token"] and now - float(_PANEL_TOKEN_CACHE["ts"]) < 1500:
        return str(_PANEL_TOKEN_CACHE["token"])

    attempts = (
        ("/api/admin/token", "form"),
        ("/api/v1/admin/token", "form"),
        ("/api/login", "json"),
        ("/api/v1/login", "json"),
        ("/api/auth/login", "json"),
        ("/api/v1/auth/login", "json"),
    )
    for path, kind in attempts:
        url = f"{PANEL_BASE_URL}{path}"
        try:
            if kind == "form":
                resp = await client.post(url, data={"username": PANEL_USERNAME, "password": PANEL_PASSWORD})
            else:
                resp = await client.post(url, json={"username": PANEL_USERNAME, "password": PANEL_PASSWORD})
        except httpx.HTTPError as exc:
            log.warning("Panel login request failed (%s): %s", path, exc)
            continue
        if resp.status_code == 200:
            try:
                tok = _parse_token(resp.json())
            except ValueError:
                tok = ""
            if tok:
                _PANEL_TOKEN_CACHE["token"] = tok
                _PANEL_TOKEN_CACHE["ts"] = now
                return tok
    return ""


async def _panel_request(
    method: str,
    endpoints: list[str],
    payload: dict[str, Any] | None = None,
    timeout: float = 20.0,
    allow_empty: bool = False,
) -> tuple[bool, int, dict[str, Any], str]:
    """خروجی: (موفق؟، status code، داده JSON، متن خطا)

    جواب ۲۰۰ که HTML باشد (مثلاً صفحه وب پنل) یا خالی ({}) «موفق» حساب نمی‌شود
    و آدرس بعدی امتحان می‌شود، مگر allow_empty=True باشد.
    """
    if not PANEL_BASE_URL:
        return False, 0, {}, "آدرس پنل (PANEL_BASE_URL) تنظیم نشده است."

    last_err = "پاسخی از پنل دریافت نشد."
    last_status = 0
    tried_urls: list[str] = []
    try:
        async with httpx.AsyncClient(timeout=timeout, verify=PANEL_VERIFY_SSL) as client:
            token = await _panel_login(client)
            headers = {"Accept": "application/json"}
            if token:
                headers["Authorization"] = f"Bearer {token}"
                headers["X-API-Key"] = token
                headers["api-key"] = token

            for path in endpoints:
                url = f"{PANEL_BASE_URL}{path}"
                tried_urls.append(f"{method.upper()} {url}")
                try:
                    if method.upper() == "GET":
                        resp = await client.get(url, headers=headers)
                    else:
                        resp = await client.request(method.upper(), url, headers=headers, json=payload)
                except httpx.HTTPError as exc:
                    last_err = f"خطای اتصال به پنل ({url}): {exc}"
                    continue

                last_status = resp.status_code
                if 200 <= resp.status_code < 300:
                    ctype = (resp.headers.get("content-type") or "").lower()
                    raw_txt = resp.text.strip()
                    head = raw_txt[:200].lower()
                    if "text/html" in ctype or head.startswith("<!doctype") or head.startswith("<html"):
                        last_err = f"{url} صفحه HTML برگرداند (آدرس API نیست)."
                        continue
                    try:
                        data = resp.json()
                    except ValueError:
                        data = {"raw_text": raw_txt, "text": raw_txt} if raw_txt else {}
                    if not isinstance(data, dict):
                        data = {"data": data}
                    if not data and not allow_empty:
                        last_err = f"{url} جواب خالی داد (HTTP {resp.status_code})."
                        continue
                    data["_url"] = url
                    data["_status"] = resp.status_code
                    return True, resp.status_code, data, ""

                if resp.status_code == 401:
                    _PANEL_TOKEN_CACHE["token"] = ""
                    last_err = f"احراز هویت پنل ناموفق بود ({url})."
                    break
                if resp.status_code == 403:
                    last_err = f"دسترسی به پنل مجاز نیست (403) در {url}."
                    break
                if resp.status_code in (404, 405):
                    last_err = f"آدرس {url} پیدا نشد ({resp.status_code})."
                    continue

                body = resp.text[:250].replace("\n", " ")
                last_err = f"پنل خطا داد ({resp.status_code}) در {url}: {body}"
                if resp.status_code < 500:
                    break
    except Exception as exc:  # noqa: BLE001
        log.exception("Panel request crashed")
        return False, last_status, {}, f"خطای غیرمنتظره در اتصال به پنل: {exc}"

    if tried_urls and last_err == "پاسخی از پنل دریافت نشد.":
        last_err = f"پاسخی از هیچ‌یک از آدرس‌ها دریافت نشد: {', '.join(tried_urls[-3:])}"
    return False, last_status, {}, last_err


async def test_panel_connection() -> tuple[bool, str]:
    if not PANEL_BASE_URL:
        return False, "PANEL_BASE_URL تنظیم نشده است."
    ok, status, data, err = await _panel_request(
        "GET",
        [
            "/api/v1/openapi.json",
            "/openapi.json",
            "/api/v1/users?limit=1",
            "/api/users?limit=1",
            "/api/system",
        ],
        timeout=15.0,
        allow_empty=True,
    )
    if ok:
        return True, f"پنل جواب JSON داد (HTTP {status}) از {data.get('_url', '')}"
    return False, err


def _looks_like_link(val: Any) -> str:
    if not isinstance(val, str):
        return ""
    s = val.strip()
    if not s:
        return ""
    low = s.lower()
    if any(low.startswith(p) for p in _LINK_PREFIXES):
        return s
    if s.startswith("/sub/") or s.startswith("/subscription/"):
        return f"{PANEL_BASE_URL}{s}" if PANEL_BASE_URL else s
    return ""


def _deep_find_link(obj: Any, depth: int = 0) -> str:
    if depth > 5 or obj is None:
        return ""
    direct = _looks_like_link(obj)
    if direct:
        return direct

    if isinstance(obj, dict):
        for k in _LINK_KEYS:
            if k in obj:
                found = _deep_find_link(obj.get(k), depth + 1)
                if found:
                    return found
        for list_key in ("links", "configs", "subscriptions", "urls", "uris"):
            if list_key in obj:
                found = _deep_find_link(obj.get(list_key), depth + 1)
                if found:
                    return found
        for k, v in obj.items():
            if k in _LINK_KEYS:
                continue
            found = _deep_find_link(v, depth + 1)
            if found:
                return found

    elif isinstance(obj, list):
        for item in obj:
            found = _deep_find_link(item, depth + 1)
            if found:
                return found

    return ""


def _extract_service_fields(data: dict[str, Any], fallback_uid: str) -> tuple[str, str]:
    u_obj: dict[str, Any] = data
    for key in ("user", "data", "client", "result", "account"):
        candidate = data.get(key)
        if isinstance(candidate, dict):
            u_obj = candidate
            break

    uid_raw = (
        u_obj.get("id")
        or u_obj.get("uuid")
        or u_obj.get("username")
        or u_obj.get("email")
        or data.get("id")
        or data.get("uuid")
        or fallback_uid
    )
    clean_link = _deep_find_link(u_obj) or _deep_find_link(data)
    clean_uid = str(uid_raw if uid_raw is not None else fallback_uid).strip() or fallback_uid
    return clean_uid, clean_link


def _lookup_endpoints(ident: str) -> list[str]:
    if PANEL_LOOKUP_PATH:
        return [PANEL_LOOKUP_PATH.replace("{uid}", ident)]
    return [
        f"/api/v1/users/{ident}",
        f"/api/v1/user/{ident}",
        f"/api/v1/services/{ident}",
        f"/api/users/{ident}",
        f"/api/user/{ident}",
        f"/api/services/{ident}",
    ]


async def _fetch_panel_user_link(identifier: str) -> str:
    if not identifier:
        return ""
    lookup_endpoints = _lookup_endpoints(identifier)
    ok, _, data, _ = await _panel_request("GET", lookup_endpoints, timeout=15.0)
    if ok:
        _, link = _extract_service_fields(data, identifier)
        return link
    return ""


async def _lookup_created_service(identifiers: list[str]) -> tuple[str, str]:
    for ident in identifiers:
        if not ident:
            continue
        ok, _, data, _ = await _panel_request("GET", _lookup_endpoints(ident), timeout=15.0)
        if ok:
            clean = {k: v for k, v in data.items() if not k.startswith("_")}
            if clean:
                uid, link = _extract_service_fields(clean, "")
                if uid or link:
                    return uid or ident, link
    return "", ""


async def provision_or_renew_panel_service(order: dict[str, Any]) -> tuple[bool, str, str, str]:
    order_id = _to_pos_int(order.get("id")) or 0
    user_id = _to_pos_int(order.get("user_id")) or 0
    days = _to_non_neg_int(order.get("days"), 0)
    gb = _to_non_neg_int(order.get("gb"), 1)
    mode = str(order.get("mode") or "new")
    target_uid = str(order.get("target_panel_uid") or "").strip()

    username_val = f"u{user_id}_o{order_id}" if mode != "renew" or not target_uid else target_uid
    payload: dict[str, Any] = {
        "username": username_val,
        "name": username_val,
        "data_limit_gb": gb,
        "traffic_limit_gb": gb,
        "data_limit": gb,
        "expire_days": days,
        "expiry_time": 0 if days <= 0 else days,
        "ip_limit": 0,
        "user_limit": 0,
        "max_devices": 0,
        "note": f"tg_user:{user_id}|order:{order_id}|unlimited_time_user",
    }
    payload.update(PANEL_EXTRA_PAYLOAD)

    if mode == "renew" and target_uid:
        if PANEL_RENEW_PATH:
            renew_endpoints = [PANEL_RENEW_PATH.replace("{uid}", target_uid)]
        else:
            renew_endpoints = [
                f"/api/v1/users/{target_uid}/renew",
                f"/api/v1/users/{target_uid}",
                f"/api/v1/services/{target_uid}/renew",
                f"/api/users/{target_uid}/renew",
                f"/api/users/{target_uid}",
                f"/api/user/{target_uid}/renew",
                f"/api/user/{target_uid}",
            ]
        ok_put, status_put, data_put, err_put = await _panel_request(
            PANEL_RENEW_METHOD, renew_endpoints, payload=payload, timeout=20.0
        )
        if ok_put:
            url_used = str(data_put.get("_url") or "")
            clean_put = {k: v for k, v in data_put.items() if not k.startswith("_")}
            uid, link = _extract_service_fields(clean_put, "")
            if not uid and not link:
                uid, link = await _lookup_created_service([target_uid])
            final_uid = uid or target_uid
            if not link:
                link = await _fetch_panel_user_link(final_uid)
            if not final_uid and not link:
                log.warning("Panel renew ok (%s) but empty uid/link. Raw: %s", url_used, clean_put)
                return False, "", "", f"پاسخ پنل ({url_used}, HTTP {status_put}) فاقد شناسه و لینک بود: {clean_put}"
            return True, final_uid, link, "تمدید با موفقیت انجام شد"
        return False, "", "", f"تمدید ناموفق بود: {err_put}"

    if PANEL_CREATE_PATH:
        create_endpoints = [PANEL_CREATE_PATH]
    else:
        create_endpoints = [
            "/api/v1/users",
            "/api/v1/services",
            "/api/users",
            "/api/user",
            "/api/create-user",
            "/api/services",
        ]
    ok_post, status_post, data_post, err_detail = await _panel_request(
        PANEL_CREATE_METHOD, create_endpoints, payload=payload, timeout=20.0
    )
    if ok_post:
        url_used = str(data_post.get("_url") or "")
        clean_post = {k: v for k, v in data_post.items() if not k.startswith("_")}
        uid, link = _extract_service_fields(clean_post, "")
        if not uid and not link:
            found_uid, found_link = await _lookup_created_service([username_val, str(order_id)])
            uid = found_uid or uid
            link = found_link or link
        if not link and uid:
            link = await _fetch_panel_user_link(uid)
        if not link and username_val:
            link = await _fetch_panel_user_link(username_val)

        if not uid and not link:
            log.warning("Panel create ok (%s, HTTP %s) but empty uid/link. Raw: %s", url_used, status_post, clean_post)
            return (
                False,
                "",
                "",
                f"پاسخ پنل ({url_used}، HTTP {status_post}) فاقد شناسه و لینک سرویس بود: {clean_post}",
            )

        final_uid = uid or username_val
        info_txt = "سرویس ایجاد شد"
        if not link:
            raw_dbg = str(clean_post)[:350]
            log.warning("Panel create ok but no link found. Raw response: %s", raw_dbg)
            info_txt += f" | بدون لینک. پاسخ خام پنل: {raw_dbg}"
        return True, final_uid, link, info_txt

    return False, "", "", err_detail


_FULFILLING: set[int] = set()
_WALLET_PAYING: set[int] = set()


async def fulfill_order_on_panel(context: ContextTypes.DEFAULT_TYPE, order_id: int) -> tuple[bool, str]:
    if order_id in _FULFILLING:
        return False, "این سفارش در حال پردازش است؛ چند لحظه صبر کنید."
    _FULFILLING.add(order_id)
    try:
        return await _fulfill_order_on_panel(context, order_id)
    finally:
        _FULFILLING.discard(order_id)


async def _fulfill_order_on_panel(context: ContextTypes.DEFAULT_TYPE, order_id: int) -> tuple[bool, str]:
    order = get_order(order_id)
    if not order:
        return False, "سفارش پیدا نشد."
    if order["status"] == "completed":
        return True, "سفارش قبلاً تکمیل شده بود."
    if order["status"] == "rejected":
        return False, "این سفارش قبلاً رد شده است."

    mode = str(order.get("mode") or "new")
    ok, panel_uid, link, info = await provision_or_renew_panel_service(order)
    if not ok:
        log.error("Provision failed for order=%s mode=%s: %s", order_id, mode, info)
        return False, info

    plan_name = str(order.get("plan_name") or "سرویس")
    gb_val = _to_non_neg_int(order.get("gb"), 0)
    days_val = _to_non_neg_int(order.get("days"), 0)
    service_name = f"{plan_name} ({gb_val}GB | {_format_time_limit(days_val)})"
    if not complete_order(order_id, link, panel_uid, service_name, mode=mode):
        return False, "ثبت نهایی سفارش در دیتابیس انجام نشد."

    msg_lines = [
        "✅ سرویس شما با موفقیت فعال شد.",
        f"📦 پلن: {_esc(plan_name)}",
        f"💾 حجم: {gb_val:,} گیگابایت",
        f"🕒 زمان: {_format_time_limit(days_val)}",
        f"👥 محدودیت کاربر: {_format_user_limit()}",
    ]
    if panel_uid:
        msg_lines.append(f"🆔 شناسه سرویس: <code>{_esc(panel_uid)}</code>")
    if link:
        msg_lines.append(f"🔗 لینک اشتراک / کانفیگ:\n<code>{_esc(link)}</code>")
    else:
        msg_lines.append("ℹ️ لینک سرویس در پنل ثبت شد؛ در صورت نیاز با پشتیبانی هماهنگ کنید.")

    target_chat_id = _to_pos_int(order.get("user_id"))
    if target_chat_id:
        try:
            await context.bot.send_message(
                chat_id=target_chat_id,
                text="\n".join(msg_lines),
                parse_mode=ParseMode.HTML,
            )
        except TelegramError as exc:
            log.warning("Failed to DM user %s for order %s: %s", target_chat_id, order_id, exc)

    return True, info


def main_reply_keyboard() -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton("🛒 خرید سرویس"), KeyboardButton("🔄 تمدید سرویس")],
        [KeyboardButton("💰 کیف پول و شارژ"), KeyboardButton("📱 سرویس‌های من")],
        [KeyboardButton("☎️ پشتیبانی"), KeyboardButton("📖 راهنما")],
    ]
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


def custom_gb_keypad() -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton("1", callback_data="gb_d:1"),
            InlineKeyboardButton("2", callback_data="gb_d:2"),
            InlineKeyboardButton("3", callback_data="gb_d:3"),
        ],
        [
            InlineKeyboardButton("4", callback_data="gb_d:4"),
            InlineKeyboardButton("5", callback_data="gb_d:5"),
            InlineKeyboardButton("6", callback_data="gb_d:6"),
        ],
        [
            InlineKeyboardButton("7", callback_data="gb_d:7"),
            InlineKeyboardButton("8", callback_data="gb_d:8"),
            InlineKeyboardButton("9", callback_data="gb_d:9"),
        ],
        [InlineKeyboardButton("0", callback_data="gb_d:0")],
        [
            InlineKeyboardButton("❌ پاک", callback_data="gb_clr"),
            InlineKeyboardButton("✅ تایید", callback_data="gb_ok"),
        ],
        [InlineKeyboardButton("◀️ بازگشت", callback_data="gb_back")],
    ]
    return InlineKeyboardMarkup(rows)


def render_custom_gb_invoice(digits: str, mode: str = "new", target_uid: str = "") -> str:
    gb_num = _to_pos_int(digits)
    if gb_num is not None:
        gb_display = f"{gb_num:,} گیگ"
        selected_display = f"{gb_num:,} گیگ"
        amount = gb_num * PRICE_PER_GB
        amount_display = f"{amount:,} تومان"
    else:
        gb_display = "–"
        selected_display = "–"
        amount_display = "0 تومان"

    header_extra = ""
    if mode == "renew" and target_uid:
        header_extra = f"\n🔄 تمدید سرویس: <code>{_esc(target_uid)}</code>"

    return (
        "💼 <b>فاکتور خرید</b>"
        f"{header_extra}\n\n"
        f"• حجم: <b>{gb_display}</b>\n\n"
        "🕒 زمان: <b>زمان نامحدود</b>\n\n"
        "👥 محدودیت کاربر: <b>بدون محدودیت</b>\n\n"
        f"💵 مبلغ: <b>{amount_display}</b>\n\n"
        "↩️ حجم موردنظر خود را با دکمه‌های زیر وارد کنید.\n"
        f"💲 هر گیگ: <b>{PRICE_PER_GB:,} تومان</b>\n"
        f"✔️ حجم انتخاب‌شده: <b>{selected_display}</b>"
    )


def plans_inline_keyboard(
    context: ContextTypes.DEFAULT_TYPE,
    plans: list[dict[str, Any]],
    mode: str = "buy",
    target_uid: str = "",
) -> InlineKeyboardMarkup:
    buttons: list[list[InlineKeyboardButton]] = []
    base_token = _register_uid_ref(context, target_uid) if (mode == "renew" and target_uid) else ""
    for p in plans:
        pid = int(p["id"])
        price_val = _to_non_neg_int(p["price"], 0)
        label = f"{p['name']} — {price_val:,} ت"
        if mode == "renew" and base_token:
            cb_data = f"rnp:{pid}:{base_token}"
        else:
            cb_data = f"buy:{pid}"
        buttons.append([InlineKeyboardButton(label, callback_data=cb_data)])

    custom_cb = "gb_start:new"
    if mode == "renew" and base_token:
        custom_cb = f"gb_start:rn:{base_token}"
    buttons.append([InlineKeyboardButton(f"🔢 حجم دلخواه (هر گیگ {PRICE_PER_GB:,} ت)", callback_data=custom_cb)])
    return InlineKeyboardMarkup(buttons)


def topup_inline_keyboard() -> InlineKeyboardMarkup:
    amounts = [50000, 100000, 200000, 500000]
    row1 = [InlineKeyboardButton(f"{a // 1000}هزار ت", callback_data=f"topup:{a}") for a in amounts[:2]]
    row2 = [InlineKeyboardButton(f"{a // 1000}هزار ت", callback_data=f"topup:{a}") for a in amounts[2:]]
    row3 = [InlineKeyboardButton("✏️ مبلغ دلخواه", callback_data="topup:custom")]
    return InlineKeyboardMarkup([row1, row2, row3])


def order_payment_keyboard(order_id: int, has_wallet_enough: bool) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if has_wallet_enough:
        rows.append([InlineKeyboardButton("💳 پرداخت از موجودی کیف پول", callback_data=f"pay_wallet:{order_id}")])
    rows.append([InlineKeyboardButton("🧾 ارسال عکس رسید کارت‌به‌کارت", callback_data=f"send_rec:{order_id}")])
    return InlineKeyboardMarkup(rows)


def admin_order_keyboard(order_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ تایید و فعال‌سازی", callback_data=f"adm_ord_ok:{order_id}"),
                InlineKeyboardButton("❌ رد سفارش", callback_data=f"adm_ord_no:{order_id}"),
            ]
        ]
    )


def admin_topup_keyboard(topup_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ تایید شارژ", callback_data=f"adm_top_ok:{topup_id}"),
                InlineKeyboardButton("❌ رد شارژ", callback_data=f"adm_top_no:{topup_id}"),
            ]
        ]
    )


async def open_custom_gb_keypad(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    mode: str = "new",
    target_uid: str = "",
) -> None:
    _reset_user_flow(context)
    context.user_data["state"] = "entering_custom_gb"
    context.user_data["gb_digits"] = ""
    context.user_data["gb_mode"] = mode
    context.user_data["gb_target_uid"] = target_uid

    txt = render_custom_gb_invoice("", mode=mode, target_uid=target_uid)
    kb = custom_gb_keypad()
    if update.callback_query and update.callback_query.message:
        await update.callback_query.message.reply_text(txt, reply_markup=kb, parse_mode=ParseMode.HTML)
    elif update.message:
        await update.message.reply_text(txt, reply_markup=kb, parse_mode=ParseMode.HTML)


async def show_plans_menu(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    mode: str = "buy",
    target_uid: str = "",
    target_name: str = "",
) -> None:
    plans = list_active_plans()
    if mode == "renew" and target_uid:
        title = f"🔄 انتخاب پلن یا حجم دلخواه برای تمدید ({target_name or target_uid}):"
    else:
        title = f"🛒 پلن آماده یا حجم دلخواه (هر گیگ {PRICE_PER_GB:,} ت — نامحدود زمانی/کاربر) را انتخاب کنید:"
    kb = plans_inline_keyboard(context, plans, mode=mode, target_uid=target_uid)
    if update.callback_query and update.callback_query.message:
        await update.callback_query.message.reply_text(title, reply_markup=kb)
    elif update.message:
        await update.message.reply_text(title, reply_markup=kb)


async def show_wallet_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user:
        return
    ensure_user(user.id, user.username or "", _user_display_name(user))
    bal = get_wallet_balance(user.id)
    txt = (
        f"💰 موجودی فعلی کیف پول شما: <b>{bal:,} تومان</b>\n\n"
        "برای افزایش موجودی، یکی از مبالغ زیر را انتخاب کنید یا مبلغ دلخواه بفرستید:"
    )
    if update.message:
        await update.message.reply_text(txt, reply_markup=topup_inline_keyboard(), parse_mode=ParseMode.HTML)


async def show_my_services(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user:
        return
    services = list_user_services(user.id)
    if not services:
        if update.message:
            await update.message.reply_text("📭 شما هنوز سرویس فعالی در ربات ثبت نکرده‌اید.")
        return

    lines = ["📱 <b>سرویس‌های ثبت‌شده شما:</b>\n"]
    for idx, s in enumerate(services[:10], start=1):
        lines.append(f"{idx}. <b>{_esc(s['service_name'])}</b>")
        lines.append(f"   شناسه: <code>{_esc(s['panel_uid'])}</code>")
        if s.get("config_link"):
            lines.append(f"   لینک: <code>{_esc(s['config_link'])}</code>")
    if update.message:
        await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def show_renew_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not update.message:
        return
    services = list_user_services(user.id)
    if not services:
        await update.message.reply_text(
            "سرویسی برای تمدید یافت نشد. ابتدا از بخش «🛒 خرید سرویس» اقدام کنید."
        )
        return

    buttons: list[list[InlineKeyboardButton]] = []
    for s in services[:10]:
        raw_uid = str(s["panel_uid"])
        uid_token = _register_uid_ref(context, raw_uid)
        cb_data = f"rns:{uid_token}"
        label = f"🔄 {str(s['service_name'])[:28]}"
        buttons.append([InlineKeyboardButton(label, callback_data=cb_data)])

    await update.message.reply_text(
        "یکی از سرویس‌های زیر را برای تمدید انتخاب کنید:",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def _send_order_summary(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    plan_data: dict[str, Any],
    mode: str = "new",
    target_uid: str = "",
) -> None:
    resolved_uid = resolve_user_service_uid(user_id, target_uid) if mode == "renew" else ""
    if mode == "renew" and not resolved_uid:
        if update.callback_query and update.callback_query.message:
            await update.callback_query.message.reply_text("شناسه سرویس برای تمدید پیدا نشد. لطفاً دوباره تلاش کنید.")
        elif update.message:
            await update.message.reply_text("شناسه سرویس برای تمدید پیدا نشد. لطفاً دوباره تلاش کنید.")
        return

    order_id = create_order(user_id, plan_data, mode=mode, target_panel_uid=resolved_uid)
    wallet_bal = get_wallet_balance(user_id)
    amount = _to_non_neg_int(plan_data["price"], 0)
    gb_val = _to_non_neg_int(plan_data["gb"], 0)
    days_val = _to_non_neg_int(plan_data["days"], 0)
    has_enough = amount > 0 and wallet_bal >= amount

    _reset_user_flow(context)
    context.user_data["state"] = "waiting_order_receipt"
    context.user_data["active_order_id"] = order_id

    txt = (
        f"🧾 سفارش شماره <b>#{order_id}</b> ایجاد شد.\n\n"
        f"📦 سرویس: {_esc(plan_data['name'])}\n"
        f"💾 حجم: <b>{gb_val:,} گیگابایت</b>\n"
        f"🕒 زمان: <b>{_format_time_limit(days_val)}</b>\n"
        f"👥 محدودیت کاربر: <b>{_format_user_limit()}</b>\n"
        f"💵 مبلغ قابل پرداخت: <b>{amount:,} تومان</b>\n"
        f"💰 موجودی کیف پول شما: <b>{wallet_bal:,} تومان</b>\n\n"
        "روش پرداخت را انتخاب کنید یا <b>عکس رسید کارت‌به‌کارت</b> را همین‌جا ارسال نمایید:\n"
        f"💳 شماره کارت: <code>{_esc(CARD_NUMBER)}</code>\n"
        f"👤 به نام: {_esc(CARD_HOLDER)}"
    )
    kb = order_payment_keyboard(order_id, has_enough)
    if update.callback_query and update.callback_query.message:
        await update.callback_query.message.reply_text(txt, reply_markup=kb, parse_mode=ParseMode.HTML)
    elif update.message:
        await update.message.reply_text(txt, reply_markup=kb, parse_mode=ParseMode.HTML)


async def begin_buy(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    plan_id: int,
    mode: str = "new",
    target_uid: str = "",
) -> None:
    user = update.effective_user
    if not user:
        return
    plan = get_plan(plan_id)
    if not plan or int(plan.get("active", 1)) != 1:
        if update.callback_query and update.callback_query.message:
            await update.callback_query.message.reply_text("این پلن در دسترس نیست.")
        return
    await _send_order_summary(update, context, user.id, plan, mode=mode, target_uid=target_uid)


async def begin_custom_gb_order(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    gb_amount: int,
    mode: str = "new",
    target_uid: str = "",
) -> None:
    user = update.effective_user
    if not user:
        return
    if gb_amount <= 0:
        if update.callback_query and update.callback_query.message:
            await update.callback_query.message.reply_text("لطفاً ابتدا حجم را با دکمه‌های عددی وارد کنید.")
        return
    custom_plan = {
        "id": 0,
        "name": f"سرویس حجمی {gb_amount:,} گیگ",
        "days": 0,
        "gb": gb_amount,
        "price": gb_amount * PRICE_PER_GB,
    }
    await _send_order_summary(update, context, user.id, custom_plan, mode=mode, target_uid=target_uid)


async def start_topup_flow(update: Update, context: ContextTypes.DEFAULT_TYPE, amount: int) -> None:
    user = update.effective_user
    if not user:
        return
    if amount < MIN_TOPUP:
        msg = f"حداقل مبلغ شارژ {MIN_TOPUP:,} تومان است."
        if update.callback_query and update.callback_query.message:
            await update.callback_query.message.reply_text(msg)
        elif update.message:
            await update.message.reply_text(msg)
        return

    _reset_user_flow(context)
    context.user_data["state"] = "waiting_topup_receipt"
    context.user_data["topup_amount"] = amount

    txt = (
        f"💳 درخواست شارژ کیف پول به مبلغ <b>{amount:,} تومان</b>\n\n"
        "لطفاً مبلغ را به کارت زیر واریز کرده و <b>عکس رسید</b> را ارسال کنید:\n"
        f"💳 شماره کارت: <code>{_esc(CARD_NUMBER)}</code>\n"
        f"👤 به نام: {_esc(CARD_HOLDER)}\n\n"
        "برای انصراف /cancel را بفرستید."
    )
    if update.callback_query and update.callback_query.message:
        await update.callback_query.message.reply_text(txt, parse_mode=ParseMode.HTML)
    elif update.message:
        await update.message.reply_text(txt, parse_mode=ParseMode.HTML)


async def _safe_edit_gb_message(q, new_text: str) -> None:
    if not q or not q.message:
        return
    try:
        await q.message.edit_text(
            text=new_text,
            reply_markup=custom_gb_keypad(),
            parse_mode=ParseMode.HTML,
        )
    except TelegramError as exc:
        if "message is not modified" not in str(exc).lower():
            log.debug("Could not edit custom GB message: %s", exc)


async def _error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("Unhandled exception while processing update: %s", context.error, exc_info=context.error)


async def _notify_admins_photo(
    context: ContextTypes.DEFAULT_TYPE,
    file_id: str,
    caption: str,
    reply_markup: InlineKeyboardMarkup,
) -> None:
    if not ADMIN_IDS:
        log.warning("ADMIN_IDS is empty; receipt notification was not sent to any admin.")
        return
    for adm_id in ADMIN_IDS:
        try:
            await context.bot.send_photo(
                chat_id=adm_id,
                photo=file_id,
                caption=caption[:1024],
                reply_markup=reply_markup,
            )
        except TelegramError as exc:
            log.warning("Failed to notify admin %s: %s", adm_id, exc)


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.message
    if not user or not msg or not msg.photo:
        return

    disp_name = _user_display_name(user)
    ensure_user(user.id, user.username or "", disp_name)
    file_id = msg.photo[-1].file_id
    state = context.user_data.get("state", "")

    if state == "waiting_topup_receipt":
        amount = _to_pos_int(context.user_data.get("topup_amount")) or 0
        if amount < MIN_TOPUP:
            _reset_user_flow(context)
            await msg.reply_text("مبلغ شارژ نامعتبر است. لطفاً دوباره از منوی کیف پول اقدام کنید.")
            return

        topup_id = create_topup(user.id, amount, file_id)
        _reset_user_flow(context)
        await msg.reply_text(
            f"✅ رسید شارژ شماره <b>#{topup_id}</b> ثبت شد و در انتظار تایید ادمین است.",
            parse_mode=ParseMode.HTML,
        )
        caption = (
            f"💰 درخواست شارژ جدید #{topup_id}\n"
            f"👤 کاربر: {disp_name} ({user.id})\n"
            f"💵 مبلغ: {amount:,} تومان"
        )
        await _notify_admins_photo(context, file_id, caption, admin_topup_keyboard(topup_id))
        return

    oid = _to_pos_int(context.user_data.get("active_order_id"))
    if oid is not None:
        order = get_order(oid)
        if not order or _to_pos_int(order.get("user_id")) != user.id:
            _reset_user_flow(context)
            await msg.reply_text("سفارش یافت نشد. لطفاً دوباره از منوی خرید اقدام کنید.")
            return
        if order["status"] not in ("awaiting_receipt", "pending_review"):
            _reset_user_flow(context)
            await msg.reply_text("این سفارش قبلاً تعیین وضعیت شده و امکان ثبت رسید جدید ندارد.")
            return
        if attach_order_receipt(oid, file_id):
            _reset_user_flow(context)
            await msg.reply_text(
                f"✅ رسید سفارش <b>#{oid}</b> دریافت شد و برای بررسی ادمین ارسال گردید.",
                parse_mode=ParseMode.HTML,
            )
            caption = (
                f"🧾 رسید سفارش جدید #{oid}\n"
                f"👤 کاربر: {disp_name} ({user.id})\n"
                f"📦 سرویس: {order['plan_name']}\n"
                f"💵 مبلغ: {_to_non_neg_int(order['amount'], 0):,} تومان"
            )
            await _notify_admins_photo(context, file_id, caption, admin_order_keyboard(oid))
        else:
            await msg.reply_text("⚠️ ثبت رسید انجام نشد. لطفاً دوباره عکس را بفرستید یا با پشتیبانی تماس بگیرید.")
        return

    if state == "entering_custom_gb":
        await msg.reply_text("ابتدا حجم موردنظر را تایید کنید تا سفارش ایجاد شود و سپس رسید بفرستید.")
        return

    await msg.reply_text(
        "برای ارسال رسید، ابتدا یک پلن یا حجم انتخاب کنید یا از بخش «💰 کیف پول و شارژ» مبلغ شارژ را مشخص کنید."
    )


_DIGIT_MAP = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.message
    if not user or not msg or not msg.text:
        return

    ensure_user(user.id, user.username or "", _user_display_name(user))
    text = msg.text.strip()
    state = context.user_data.get("state", "")

    if state == "waiting_custom_topup":
        digits = text.translate(_DIGIT_MAP).replace(",", "").replace("٬", "").replace(" ", "")
        amount = _to_pos_int(digits)
        if amount is None:
            await msg.reply_text("لطفاً مبلغ را به صورت عدد مثبت (تومان) وارد کنید یا /cancel بزنید.")
            return
        await start_topup_flow(update, context, amount)
        return

    if text == "🛒 خرید سرویس":
        _reset_user_flow(context)
        await show_plans_menu(update, context, mode="buy")
        return

    if text == "🔄 تمدید سرویس":
        _reset_user_flow(context)
        await show_renew_menu(update, context)
        return

    if text == "💰 کیف پول و شارژ":
        _reset_user_flow(context)
        await show_wallet_menu(update, context)
        return

    if text == "📱 سرویس‌های من":
        _reset_user_flow(context)
        await show_my_services(update, context)
        return

    if text == "☎️ پشتیبانی":
        _reset_user_flow(context)
        await msg.reply_text(
            f"☎️ برای ارتباط با پشتیبانی پیام دهید: {_esc(SUPPORT_USERNAME)}",
            parse_mode=ParseMode.HTML,
        )
        return

    if text == "📖 راهنما":
        _reset_user_flow(context)
        await help_cmd(update, context)
        return

    _reset_user_flow(context)
    await msg.reply_text("لطفاً یکی از گزینه‌های منو را انتخاب کنید.", reply_markup=main_reply_keyboard())


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not update.message:
        return
    _reset_user_flow(context)
    ensure_user(user.id, user.username or "", _user_display_name(user))
    await update.message.reply_text(
        f"سلام {_esc(_user_display_name(user))} 👋\nبه ربات فروش و مدیریت سرویس خوش آمدید.",
        reply_markup=main_reply_keyboard(),
        parse_mode=ParseMode.HTML,
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    txt = (
        "📖 <b>راهنمای استفاده از ربات:</b>\n"
        f"• از دکمه «🛒 خرید سرویس» می‌توانید حجم دلخواه (هر گیگ {PRICE_PER_GB:,} تومان، زمان نامحدود و بدون محدودیت کاربر) یا پلن آماده انتخاب کنید.\n"
        "• می‌توانید از موجودی کیف پول پرداخت کنید یا عکس رسید کارت‌به‌کارت بفرستید.\n"
        "• برای لغو عملیات جاری دستور /cancel را ارسال کنید.\n"
        "• مدیران: /panel_test (تست اتصال)، /panel_docs (مستندات API پنل)، /panel_get مسیر (خواندن یک آدرس پنل)."
    )
    await update.message.reply_text(txt, parse_mode=ParseMode.HTML)


async def support_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text(f"☎️ پشتیبانی: {_esc(SUPPORT_USERNAME)}", parse_mode=ParseMode.HTML)


async def cancel_flow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    _reset_user_flow(context)
    if update.message:
        await update.message.reply_text("عملیات جاری لغو شد.", reply_markup=main_reply_keyboard())


async def panel_test_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not update.message:
        return
    if not is_admin(user.id):
        await update.message.reply_text("این دستور مخصوص مدیران ربات است.")
        return
    await update.message.reply_text("⏳ در حال تست ارتباط با پنل...")
    ok, info = await test_panel_connection()
    prefix = "✅" if ok else "❌"
    await update.message.reply_text(f"{prefix} {info}")


_OPENAPI_CANDIDATES = (
    "/api/v1/openapi.json",
    "/openapi.json",
    "/api/openapi.json",
    "/api/v1/docs/openapi.json",
    "/docs/openapi.json",
)


def _panel_auth_headers() -> dict[str, str]:
    headers = {"Accept": "application/json"}
    if PANEL_API_TOKEN:
        headers["Authorization"] = f"Bearer {PANEL_API_TOKEN}"
        headers["X-API-Key"] = PANEL_API_TOKEN
        headers["api-key"] = PANEL_API_TOKEN
    return headers


def _redact(text: str) -> str:
    out = text
    for secret in (PANEL_API_TOKEN, PANEL_PASSWORD, BOT_TOKEN):
        if secret:
            out = out.replace(secret, "***")
    return out


async def _fetch_openapi() -> tuple[dict[str, Any] | None, str]:
    if not PANEL_BASE_URL:
        return None, "PANEL_BASE_URL تنظیم نشده است."
    tried: list[str] = []
    try:
        async with httpx.AsyncClient(timeout=20.0, verify=PANEL_VERIFY_SSL, follow_redirects=True) as client:
            headers = _panel_auth_headers()
            urls = [f"{PANEL_BASE_URL}{p}" for p in _OPENAPI_CANDIDATES]
            try:
                page = await client.get(f"{PANEL_BASE_URL}/api/v1/docs", headers=headers)
                for found in re.findall(r"[\"']([^\"']*openapi[^\"']*\.json)[\"']", page.text):
                    urls.append(urljoin(f"{PANEL_BASE_URL}/api/v1/docs", found))
                for found in re.findall(r"url\s*:\s*[\"']([^\"']+)[\"']", page.text):
                    urls.append(urljoin(f"{PANEL_BASE_URL}/api/v1/docs", found))
            except httpx.HTTPError as exc:
                tried.append(f"docs: {exc}")
            seen: set[str] = set()
            for url in urls:
                if url in seen:
                    continue
                seen.add(url)
                try:
                    resp = await client.get(url, headers=headers)
                except httpx.HTTPError as exc:
                    tried.append(f"{url} -> {exc}")
                    continue
                try:
                    spec = resp.json()
                except ValueError:
                    tried.append(f"{url} -> HTTP {resp.status_code} (JSON نیست)")
                    continue
                if isinstance(spec, dict) and isinstance(spec.get("paths"), dict):
                    return spec, url
                tried.append(f"{url} -> HTTP {resp.status_code} (paths ندارد)")
    except Exception as exc:  # noqa: BLE001
        log.exception("openapi fetch crashed")
        return None, f"خطا: {exc}"
    return None, "فایل OpenAPI پیدا نشد.\n" + "\n".join(tried[-6:])


def _resolve_ref(spec: dict[str, Any], node: Any, depth: int = 0) -> Any:
    if depth > 6 or not isinstance(node, dict):
        return node
    ref = node.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/"):
        cur: Any = spec
        for part in ref[2:].split("/"):
            cur = cur.get(part, {}) if isinstance(cur, dict) else {}
        return _resolve_ref(spec, cur, depth + 1)
    return node


def _schema_fields(spec: dict[str, Any], schema: Any, depth: int = 0) -> list[str]:
    schema = _resolve_ref(spec, schema)
    if not isinstance(schema, dict) or depth > 2:
        return []
    for key in ("allOf", "anyOf", "oneOf"):
        if isinstance(schema.get(key), list):
            out: list[str] = []
            for sub in schema[key]:
                out.extend(_schema_fields(spec, sub, depth + 1))
            return out
    props = schema.get("properties")
    if not isinstance(props, dict):
        return []
    required = set(schema.get("required") or [])
    fields: list[str] = []
    for name, sub in props.items():
        sub = _resolve_ref(spec, sub)
        typ = sub.get("type", "") if isinstance(sub, dict) else ""
        fields.append(f"{name}{'*' if name in required else ''}{':' + str(typ) if typ else ''}")
    return fields


def _summarize_openapi(spec: dict[str, Any], needle: str = "") -> list[str]:
    lines: list[str] = []
    needle = needle.lower().strip()
    for path, methods in (spec.get("paths") or {}).items():
        if not isinstance(methods, dict):
            continue
        for method, op in methods.items():
            if method.lower() not in ("get", "post", "put", "patch", "delete") or not isinstance(op, dict):
                continue
            summary = str(op.get("summary") or op.get("operationId") or "")
            if needle and needle not in f"{path} {summary}".lower():
                continue
            lines.append(f"{method.upper()} {path} - {summary}".strip(" -"))
            body = _resolve_ref(spec, op.get("requestBody") or {})
            content = body.get("content", {}) if isinstance(body, dict) else {}
            for ctype in ("application/json", "application/x-www-form-urlencoded"):
                if ctype in content:
                    fields = _schema_fields(spec, content[ctype].get("schema"))
                    if fields:
                        lines.append("   body: " + ", ".join(fields))
                    break
    return lines


async def _reply_chunks(msg, text: str, limit: int = 3500, max_chunks: int = 12) -> None:
    chunks: list[str] = []
    cur = ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > limit:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    if cur.strip():
        chunks.append(cur)
    for part in chunks[:max_chunks]:
        await msg.reply_text(part)
    if len(chunks) > max_chunks:
        await msg.reply_text("... خروجی طولانی بود؛ برای محدود کردن بنویس: /panel_docs user")


async def panel_docs_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.message
    if not user or not msg:
        return
    if not is_admin(user.id):
        await msg.reply_text("این دستور مخصوص مدیران ربات است.")
        return
    await msg.reply_text("⏳ در حال خواندن مستندات پنل...")
    spec, info = await _fetch_openapi()
    if spec is None:
        await msg.reply_text(f"❌ {_redact(info)}")
        return
    needle = " ".join(context.args or [])
    lines = _summarize_openapi(spec, needle)
    if not lines:
        await msg.reply_text("چیزی پیدا نشد. بدون فیلتر امتحان کن: /panel_docs")
        return
    await msg.reply_text(f"✅ منبع: {info}\nتعداد خط: {len(lines)}")
    await _reply_chunks(msg, _redact("\n".join(lines)))


async def panel_get_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.message
    if not user or not msg:
        return
    if not is_admin(user.id):
        await msg.reply_text("این دستور مخصوص مدیران ربات است.")
        return
    path = (context.args[0] if context.args else "").strip()
    if not path.startswith("/") or "://" in path or ".." in path:
        await msg.reply_text("نمونه استفاده: /panel_get /api/v1/users")
        return
    if not PANEL_BASE_URL:
        await msg.reply_text("PANEL_BASE_URL تنظیم نشده است.")
        return
    try:
        async with httpx.AsyncClient(timeout=20.0, verify=PANEL_VERIFY_SSL) as client:
            resp = await client.get(f"{PANEL_BASE_URL}{path}", headers=_panel_auth_headers())
    except httpx.HTTPError as exc:
        await msg.reply_text(f"❌ خطای اتصال: {_redact(str(exc))}")
        return
    body = _redact(resp.text[:1500])
    await msg.reply_text(f"HTTP {resp.status_code}\n{resp.headers.get('content-type', '')}\n\n{body}")


async def _safe_edit_caption(q, new_caption: str) -> None:
    if not q or not q.message:
        return
    try:
        await q.message.edit_caption(caption=new_caption[:1024])
    except TelegramError:
        try:
            await q.message.reply_text(new_caption[-500:])
        except TelegramError:
            pass


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not q or not q.from_user or not q.message:
        return

    try:
        await q.answer()
    except TelegramError:
        pass

    data = q.data or ""
    if not data:
        return

    user_id = q.from_user.id
    ensure_user(user_id, q.from_user.username or "", _user_display_name(q.from_user))

    if data.startswith("gb_start:"):
        tail = data.split(":", 1)[1].strip()
        if tail == "new":
            await open_custom_gb_keypad(update, context, mode="new")
        elif tail.startswith("rn:"):
            uid_ref = tail[3:].strip()
            full_uid = _lookup_uid_ref(context, user_id, uid_ref)
            if full_uid:
                await open_custom_gb_keypad(update, context, mode="renew", target_uid=full_uid)
            else:
                await q.message.reply_text("این دکمه منقضی شده است. لطفاً دوباره از «🔄 تمدید سرویس» اقدام کنید.")
        return

    if data.startswith("gb_d:"):
        digit = data.split(":", 1)[1].strip()
        if len(digit) == 1 and digit in "0123456789":
            cur_digits = str(context.user_data.get("gb_digits") or "")
            if cur_digits == "0":
                cur_digits = ""
            if len(cur_digits) < 4:
                cur_digits += digit
            context.user_data["state"] = "entering_custom_gb"
            context.user_data["gb_digits"] = cur_digits
            mode = str(context.user_data.get("gb_mode") or "new")
            target_uid = str(context.user_data.get("gb_target_uid") or "")
            await _safe_edit_gb_message(
                q,
                render_custom_gb_invoice(cur_digits, mode=mode, target_uid=target_uid),
            )
        return

    if data == "gb_clr":
        context.user_data["state"] = "entering_custom_gb"
        context.user_data["gb_digits"] = ""
        mode = str(context.user_data.get("gb_mode") or "new")
        target_uid = str(context.user_data.get("gb_target_uid") or "")
        await _safe_edit_gb_message(
            q,
            render_custom_gb_invoice("", mode=mode, target_uid=target_uid),
        )
        return

    if data == "gb_ok":
        cur_digits = str(context.user_data.get("gb_digits") or "")
        gb_val = _to_pos_int(cur_digits)
        if gb_val is None:
            await q.message.reply_text("لطفاً ابتدا حجم موردنظر (حداقل ۱ گیگ) را وارد کنید.")
            return
        mode = str(context.user_data.get("gb_mode") or "new")
        target_uid = str(context.user_data.get("gb_target_uid") or "")
        await begin_custom_gb_order(update, context, gb_val, mode=mode, target_uid=target_uid)
        return

    if data == "gb_back":
        mode = str(context.user_data.get("gb_mode") or "new")
        target_uid = str(context.user_data.get("gb_target_uid") or "")
        _reset_user_flow(context)
        if mode == "renew" and target_uid:
            await show_plans_menu(update, context, mode="renew", target_uid=target_uid, target_name=target_uid)
        else:
            await show_plans_menu(update, context, mode="buy")
        return

    if ":" not in data:
        return

    if data.startswith("buy:"):
        plan_id = _to_pos_int(data.split(":", 1)[1])
        if plan_id is not None:
            await begin_buy(update, context, plan_id, mode="new")
        return

    if data.startswith("rns:"):
        raw_token = data.split(":", 1)[1].strip()
        if raw_token:
            full_uid = _lookup_uid_ref(context, user_id, raw_token)
            if full_uid:
                await show_plans_menu(update, context, mode="renew", target_uid=full_uid, target_name=full_uid)
            else:
                await q.message.reply_text("این دکمه منقضی شده است. لطفاً دوباره از «🔄 تمدید سرویس» اقدام کنید.")
        return

    if data.startswith("rnp:"):
        parts = data.split(":", 2)
        if len(parts) == 3:
            pid = _to_pos_int(parts[1])
            puid = _lookup_uid_ref(context, user_id, parts[2].strip())
            if pid is not None and puid:
                await begin_buy(update, context, pid, mode="renew", target_uid=puid)
            else:
                await q.message.reply_text("این دکمه منقضی شده است. لطفاً دوباره از «🔄 تمدید سرویس» اقدام کنید.")
        return

    if data.startswith("topup:"):
        val = data.split(":", 1)[1].strip()
        if val == "custom":
            _reset_user_flow(context)
            context.user_data["state"] = "waiting_custom_topup"
            await q.message.reply_text(
                f"✏️ مبلغ شارژ مورد نظر را به تومان وارد کنید (حداقل {MIN_TOPUP:,} تومان) یا /cancel بزنید:"
            )
        else:
            amt_opt = _to_pos_int(val)
            if amt_opt is not None:
                await start_topup_flow(update, context, amt_opt)
        return

    if data.startswith("send_rec:"):
        order_id = _to_pos_int(data.split(":", 1)[1])
        if order_id is None:
            return
        order = get_order(order_id)
        if not order or _to_pos_int(order.get("user_id")) != user_id:
            await q.message.reply_text("سفارش یافت نشد.")
            return
        if order["status"] not in ("awaiting_receipt", "pending_review"):
            await q.message.reply_text("این سفارش قبلاً تعیین وضعیت شده است.")
            return
        _reset_user_flow(context)
        context.user_data["state"] = "waiting_order_receipt"
        context.user_data["active_order_id"] = order_id
        await q.message.reply_text(
            f"🧾 لطفاً عکس رسید سفارش <b>#{order_id}</b> را همین‌جا ارسال کنید:",
            parse_mode=ParseMode.HTML,
        )
        return

    if data.startswith("pay_wallet:"):
        order_id = _to_pos_int(data.split(":", 1)[1])
        if order_id is None:
            return
        if order_id in _WALLET_PAYING:
            await q.message.reply_text("⏳ پرداخت این سفارش در حال انجام است.")
            return
        _WALLET_PAYING.add(order_id)
        try:
            order = get_order(order_id)
            if not order or _to_pos_int(order.get("user_id")) != user_id:
                await q.message.reply_text("سفارش یافت نشد.")
                return
            if order["status"] not in ("awaiting_receipt", "pending_review"):
                await q.message.reply_text("این سفارش قابل پرداخت از کیف پول نیست.")
                return

            amt = _to_non_neg_int(order["amount"], 0)
            if amt <= 0 or not adjust_wallet_balance(user_id, -amt):
                await q.message.reply_text("موجودی کیف پول شما کافی نیست.")
                return

            try:
                ok, msg_txt = await fulfill_order_on_panel(context, order_id)
            except Exception as exc:  # noqa: BLE001
                log.exception("fulfill_order_on_panel crashed for order %s", order_id)
                ok, msg_txt = False, str(exc)

            if ok:
                _reset_user_flow(context)
                await q.message.reply_text("✅ پرداخت از کیف پول انجام شد و سرویس شما فعال گردید.")
            else:
                if not adjust_wallet_balance(user_id, amt):
                    log.error("CRITICAL: Failed to refund %s to user %s", amt, user_id)
                await q.message.reply_text(
                    f"⚠️ فعال‌سازی در پنل ناموفق بود؛ مبلغ به کیف پول برگشت داده شد.\nعلت: {msg_txt}"
                )
        finally:
            _WALLET_PAYING.discard(order_id)
        return

    if data.startswith("adm_"):
        if not is_admin(user_id):
            await q.message.reply_text("شما دسترسی ادمین ندارید.")
            return

        parts = data.split(":", 1)
        if len(parts) != 2:
            return
        action, item_id_s = parts
        item_id = _to_pos_int(item_id_s)
        if item_id is None:
            return

        if action == "adm_ord_ok":
            await q.message.reply_text(f"⏳ در حال فعال‌سازی سفارش #{item_id} روی پنل...")
            try:
                ok, msg_txt = await fulfill_order_on_panel(context, item_id)
            except Exception as exc:  # noqa: BLE001
                log.exception("fulfill_order_on_panel crashed for order %s", item_id)
                await q.message.reply_text(f"⚠️ خطای داخلی در فعال‌سازی سفارش #{item_id}:\n{exc}")
                return
            if ok:
                await _safe_edit_caption(
                    q, (q.message.caption or "") + f"\n\n✅ تایید و فعال شد ({msg_txt})"
                )
            else:
                await q.message.reply_text(f"⚠️ خطا در فعال‌سازی سفارش #{item_id}:\n{msg_txt}")
            return

        if action == "adm_ord_no":
            order = get_order(item_id)
            if order and reject_order_if_pending(item_id):
                target_uid = _to_pos_int(order.get("user_id"))
                if target_uid:
                    try:
                        await context.bot.send_message(
                            chat_id=target_uid,
                            text=f"❌ سفارش شماره {item_id} توسط ادمین رد شد.",
                        )
                    except TelegramError:
                        pass
                await _safe_edit_caption(q, (q.message.caption or "") + "\n\n❌ رد شد.")
            else:
                await q.message.reply_text(f"⚠️ سفارش #{item_id} قبلاً تعیین وضعیت شده یا پیدا نشد.")
            return

        if action == "adm_top_ok":
            topup = get_topup(item_id)
            if topup and transition_topup_status(item_id, "approved"):
                topup_amt = _to_non_neg_int(topup["amount"], 0)
                target_uid = _to_pos_int(topup.get("user_id"))
                if target_uid and topup_amt > 0:
                    adjust_wallet_balance(target_uid, topup_amt)
                    try:
                        await context.bot.send_message(
                            chat_id=target_uid,
                            text=f"✅ شارژ کیف پول به مبلغ {topup_amt:,} تومان تایید و به حساب شما اضافه شد.",
                        )
                    except TelegramError:
                        pass
                await _safe_edit_caption(q, (q.message.caption or "") + "\n\n✅ شارژ تایید شد.")
            else:
                await q.message.reply_text(f"⚠️ شارژ #{item_id} قبلاً تعیین وضعیت شده یا پیدا نشد.")
            return

        if action == "adm_top_no":
            topup = get_topup(item_id)
            if topup and transition_topup_status(item_id, "rejected"):
                target_uid = _to_pos_int(topup.get("user_id"))
                if target_uid:
                    try:
                        await context.bot.send_message(
                            chat_id=target_uid,
                            text=f"❌ درخواست شارژ کیف پول شماره {item_id} رد شد.",
                        )
                    except TelegramError:
                        pass
                await _safe_edit_caption(q, (q.message.caption or "") + "\n\n❌ رد شد.")
            else:
                await q.message.reply_text(f"⚠️ شارژ #{item_id} قبلاً تعیین وضعیت شده یا پیدا نشد.")
            return


def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN تنظیم نشده است.")

    # جلوگیری از چاپ توکن ربات در لاگ
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    init_db()
    app = Application.builder().token(BOT_TOKEN).concurrent_updates(True).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("support", support_cmd))
    app.add_handler(CommandHandler("cancel", cancel_flow))
    app.add_handler(CommandHandler("panel_test", panel_test_cmd))
    app.add_handler(CommandHandler("panel_docs", panel_docs_cmd))
    app.add_handler(CommandHandler("panel_get", panel_get_cmd))

    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_error_handler(_error_handler)

    log.info("Bot started.")
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
