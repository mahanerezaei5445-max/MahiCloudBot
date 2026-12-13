import html
import logging
import os
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timezone
from typing import Any, Callable, Optional, TypeVar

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
log = logging.getLogger("nyx_v2ray_bot")

T = TypeVar("T")


def _parse_int_env(name: str, default: int, min_val: Optional[int] = None) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        val = default
    else:
        try:
            val = int(raw)
        except ValueError:
            log.warning("Invalid integer for %s='%s', using default=%s", name, raw, default)
            val = default
    if min_val is not None and val < min_val:
        return default
    return val


BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
PANEL_BASE_URL = os.getenv("PANEL_BASE_URL", "https://panel.nyxcraft.ir").strip().rstrip("/")
PANEL_API_TOKEN = os.getenv("PANEL_API_TOKEN", "").strip()
PANEL_USERNAME = os.getenv("PANEL_USERNAME", "").strip()
PANEL_PASSWORD = os.getenv("PANEL_PASSWORD", "").strip()
ADMIN_IDS_RAW = os.getenv("ADMIN_IDS", "").strip()
SUPPORT_USERNAME = os.getenv("SUPPORT_USERNAME", "@Support").strip()
CARD_NUMBER = os.getenv("CARD_NUMBER", "6037-XXXX-XXXX-XXXX").strip()
CARD_HOLDER = os.getenv("CARD_HOLDER", "نام صاحب حساب").strip()
DB_PATH = os.getenv("DB_PATH", "bot_data.db").strip() or "bot_data.db"
MIN_TOPUP = _parse_int_env("MIN_TOPUP", 10000, min_val=1)

DEFAULT_PLANS = [
    {"id": 1, "name": "پلن یک‌ماهه ۳۰ گیگ", "days": 30, "gb": 30, "price": 75000},
    {"id": 2, "name": "پلن یک‌ماهه ۶۰ گیگ", "days": 30, "gb": 60, "price": 125000},
    {"id": 3, "name": "پلن دوماهه ۱۰۰ گیگ", "days": 60, "gb": 100, "price": 195000},
]

_PANEL_TOKEN_CACHE: dict[str, str] = {"token": ""}


def parse_admin_ids(raw: str) -> set[int]:
    ids: set[int] = set()
    for item in raw.replace(";", ",").split(","):
        s = item.strip()
        if s.isdigit():
            uid = int(s)
            if uid > 0:
                ids.add(uid)
    return ids


ADMIN_IDS = parse_admin_ids(ADMIN_IDS_RAW)


def is_admin(user_id: Optional[int]) -> bool:
    return bool(user_id is not None and user_id in ADMIN_IDS)


def _to_pos_int(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val if val > 0 else None
    s = str(val).strip()
    if s.isdigit():
        num = int(s)
        return num if num > 0 else None
    return None


def _to_non_neg_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, int):
        return val if val >= 0 else default
    s = str(val).strip()
    if s.isdigit():
        return int(s)
    return default


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _esc(text: Any) -> str:
    return html.escape(str(text or ""), quote=True)


def _reset_user_flow(context: ContextTypes.DEFAULT_TYPE) -> None:
    for key in ("state", "active_order_id", "topup_amount"):
        context.user_data.pop(key, None)


def _get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=30000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def _run_db(fn: Callable[[sqlite3.Connection], T], commit: bool = False) -> T:
    with closing(_get_conn()) as conn:
        result = fn(conn)
        if commit:
            conn.commit()
        return result


def init_db() -> None:
    def _setup(conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT DEFAULT '',
                full_name TEXT DEFAULT '',
                wallet INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS plans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                days INTEGER NOT NULL,
                gb INTEGER NOT NULL,
                price INTEGER NOT NULL,
                active INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                plan_id INTEGER NOT NULL,
                plan_name TEXT NOT NULL,
                days INTEGER NOT NULL,
                gb INTEGER NOT NULL,
                amount INTEGER NOT NULL,
                mode TEXT NOT NULL DEFAULT 'new',
                target_panel_uid TEXT DEFAULT '',
                receipt_file_id TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'awaiting_receipt',
                config_link TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS topups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                amount INTEGER NOT NULL,
                receipt_file_id TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS user_services (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                panel_uid TEXT NOT NULL,
                service_name TEXT NOT NULL,
                config_link TEXT DEFAULT '',
                created_at TEXT NOT NULL
            );
            """
        )
        row = conn.execute("SELECT COUNT(*) AS cnt FROM plans;").fetchone()
        if row and int(row["cnt"]) == 0:
            for p in DEFAULT_PLANS:
                conn.execute(
                    "INSERT INTO plans (name, days, gb, price, active) VALUES (?, ?, ?, ?, 1);",
                    (p["name"], p["days"], p["gb"], p["price"]),
                )

    _run_db(_setup, commit=True)


def ensure_user(user_id: int, username: str = "", full_name: str = "") -> None:
    if user_id <= 0:
        return
    now = _now_iso()

    def _op(conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            INSERT INTO users (user_id, username, full_name, wallet, created_at)
            VALUES (?, ?, ?, 0, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = CASE WHEN excluded.username != '' THEN excluded.username ELSE users.username END,
                full_name = CASE WHEN excluded.full_name != '' THEN excluded.full_name ELSE users.full_name END;
            """,
            (user_id, username or "", full_name or "", now),
        )

    _run_db(_op, commit=True)


def get_wallet_balance(user_id: int) -> int:
    if user_id <= 0:
        return 0

    def _op(conn: sqlite3.Connection) -> int:
        row = conn.execute("SELECT wallet FROM users WHERE user_id = ?;", (user_id,)).fetchone()
        return _to_non_neg_int(row["wallet"], 0) if row else 0

    return _run_db(_op, commit=False)


def adjust_wallet_balance(user_id: int, delta: int) -> bool:
    if user_id <= 0:
        return False
    if delta == 0:
        return True
    ensure_user(user_id)

    def _op(conn: sqlite3.Connection) -> bool:
        if delta < 0:
            cur = conn.execute(
                "UPDATE users SET wallet = wallet + ? WHERE user_id = ? AND wallet >= ?;",
                (delta, user_id, abs(delta)),
            )
            return cur.rowcount > 0
        cur = conn.execute(
            "UPDATE users SET wallet = wallet + ? WHERE user_id = ?;",
            (delta, user_id),
        )
        return cur.rowcount > 0

    return _run_db(_op, commit=True)


def list_active_plans() -> list[dict[str, Any]]:
    def _op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT id, name, days, gb, price FROM plans WHERE active = 1 ORDER BY id ASC;"
        ).fetchall()
        return [dict(r) for r in rows]

    return _run_db(_op, commit=False)


def get_plan(plan_id: int) -> Optional[dict[str, Any]]:
    def _op(conn: sqlite3.Connection) -> Optional[dict[str, Any]]:
        row = conn.execute(
            "SELECT id, name, days, gb, price, active FROM plans WHERE id = ?;",
            (plan_id,),
        ).fetchone()
        return dict(row) if row else None

    return _run_db(_op, commit=False)


def create_order(
    user_id: int,
    plan: dict[str, Any],
    mode: str = "new",
    target_panel_uid: str = "",
) -> int:
    ensure_user(user_id)
    now = _now_iso()

    def _op(conn: sqlite3.Connection) -> int:
        cur = conn.execute(
            """
            INSERT INTO orders (
                user_id, plan_id, plan_name, days, gb, amount,
                mode, target_panel_uid, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'awaiting_receipt', ?, ?);
            """,
            (
                user_id,
                int(plan["id"]),
                str(plan["name"]),
                _to_non_neg_int(plan["days"], 30),
                _to_non_neg_int(plan["gb"], 30),
                _to_non_neg_int(plan["price"], 0),
                mode,
                str(target_panel_uid or ""),
                now,
                now,
            ),
        )
        return int(cur.lastrowid)

    return _run_db(_op, commit=True)


def get_order(order_id: int) -> Optional[dict[str, Any]]:
    def _op(conn: sqlite3.Connection) -> Optional[dict[str, Any]]:
        row = conn.execute("SELECT * FROM orders WHERE id = ?;", (order_id,)).fetchone()
        return dict(row) if row else None

    return _run_db(_op, commit=False)


def attach_order_receipt(order_id: int, file_id: str) -> bool:
    if not file_id:
        return False
    now = _now_iso()

    def _op(conn: sqlite3.Connection) -> bool:
        cur = conn.execute(
            """
            UPDATE orders
            SET receipt_file_id = ?, status = 'pending_review', updated_at = ?
            WHERE id = ? AND status IN ('awaiting_receipt', 'pending_review');
            """,
            (file_id, now, order_id),
        )
        return cur.rowcount > 0

    return _run_db(_op, commit=True)


def reject_order_if_pending(order_id: int) -> bool:
    now = _now_iso()

    def _op(conn: sqlite3.Connection) -> bool:
        cur = conn.execute(
            """
            UPDATE orders
            SET status = 'rejected', updated_at = ?
            WHERE id = ? AND status IN ('awaiting_receipt', 'pending_review');
            """,
            (now, order_id),
        )
        return cur.rowcount > 0

    return _run_db(_op, commit=True)


def complete_order(
    order_id: int,
    config_link: str,
    panel_uid: str,
    service_name: str,
    mode: str = "new",
) -> bool:
    now = _now_iso()

    def _op(conn: sqlite3.Connection) -> bool:
        order_row = conn.execute("SELECT * FROM orders WHERE id = ?;", (order_id,)).fetchone()
        if not order_row:
            return False
        if order_row["status"] == "completed":
            return True
        if order_row["status"] == "rejected":
            return False
        cur = conn.execute(
            """
            UPDATE orders
            SET status = 'completed', config_link = ?, target_panel_uid = ?, updated_at = ?
            WHERE id = ? AND status != 'rejected';
            """,
            (config_link, panel_uid, now, order_id),
        )
        if cur.rowcount == 0:
            return False
        uid_val = int(order_row["user_id"])
        if panel_uid:
            existing = conn.execute(
                "SELECT id FROM user_services WHERE user_id = ? AND panel_uid = ? ORDER BY id DESC LIMIT 1;",
                (uid_val, panel_uid),
            ).fetchone()
            if mode == "renew" and existing:
                conn.execute(
                    """
                    UPDATE user_services
                    SET service_name = ?, config_link = CASE WHEN ? != '' THEN ? ELSE config_link END, created_at = ?
                    WHERE id = ?;
                    """,
                    (service_name, config_link, config_link, now, int(existing["id"])),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO user_services (user_id, panel_uid, service_name, config_link, created_at)
                    VALUES (?, ?, ?, ?, ?);
                    """,
                    (uid_val, panel_uid, service_name, config_link, now),
                )
        return True

    return _run_db(_op, commit=True)


def create_topup(user_id: int, amount: int, receipt_file_id: str) -> int:
    ensure_user(user_id)
    now = _now_iso()

    def _op(conn: sqlite3.Connection) -> int:
        cur = conn.execute(
            """
            INSERT INTO topups (user_id, amount, receipt_file_id, status, created_at, updated_at)
            VALUES (?, ?, ?, 'pending', ?, ?);
            """,
            (user_id, amount, receipt_file_id, now, now),
        )
        return int(cur.lastrowid)

    return _run_db(_op, commit=True)


def get_topup(topup_id: int) -> Optional[dict[str, Any]]:
    def _op(conn: sqlite3.Connection) -> Optional[dict[str, Any]]:
        row = conn.execute("SELECT * FROM topups WHERE id = ?;", (topup_id,)).fetchone()
        return dict(row) if row else None

    return _run_db(_op, commit=False)


def transition_topup_status(topup_id: int, new_status: str) -> bool:
    if new_status not in ("approved", "rejected"):
        return False
    now = _now_iso()

    def _op(conn: sqlite3.Connection) -> bool:
        cur = conn.execute(
            """
            UPDATE topups
            SET status = ?, updated_at = ?
            WHERE id = ? AND status = 'pending';
            """,
            (new_status, now, topup_id),
        )
        return cur.rowcount > 0

    return _run_db(_op, commit=True)


def list_user_services(user_id: int) -> list[dict[str, Any]]:
    def _op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
        rows = conn.execute(
            """
            SELECT id, panel_uid, service_name, config_link, created_at
            FROM user_services
            WHERE user_id = ?
            ORDER BY id DESC;
            """,
            (user_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    return _run_db(_op, commit=False)


def resolve_user_service_uid(user_id: int, uid_prefix: str) -> str:
    clean = (uid_prefix or "").strip()
    if not clean:
        return ""

    def _op(conn: sqlite3.Connection) -> str:
        exact = conn.execute(
            """
            SELECT panel_uid FROM user_services
            WHERE user_id = ? AND panel_uid = ?
            ORDER BY id DESC LIMIT 1;
            """,
            (user_id, clean),
        ).fetchone()
        if exact:
            return str(exact["panel_uid"])
        row = conn.execute(
            """
            SELECT panel_uid FROM user_services
            WHERE user_id = ? AND panel_uid LIKE ?
            ORDER BY id DESC LIMIT 1;
            """,
            (user_id, f"{clean}%"),
        ).fetchone()
        return str(row["panel_uid"]) if row else clean

    return _run_db(_op, commit=False)
    def _register_uid_ref(context: ContextTypes.DEFAULT_TYPE, panel_uid: str) -> str:
    clean_uid = (panel_uid or "").strip()
    if not clean_uid:
        return ""
    store = context.bot_data.setdefault("uid_refs", {})
    if len(clean_uid.encode("utf-8")) <= 44:
        return clean_uid
    for k, v in store.items():
        if v == clean_uid:
            return f"ref:{k}"
    key = uuid.uuid4().hex[:10]
    store[key] = clean_uid
    if len(store) > 500:
        for ok in list(store.keys())[:100]:
            store.pop(ok, None)
    return f"ref:{key}"


def _lookup_uid_ref(context: ContextTypes.DEFAULT_TYPE, user_id: int, raw_ref: str) -> str:
    s = (raw_ref or "").strip()
    if not s:
        return ""
    if s.startswith("ref:"):
        code = s[4:]
        store = context.bot_data.get("uid_refs", {})
        if code in store:
            return str(store[code])
    return resolve_user_service_uid(user_id, s)


def _safe_json(resp: httpx.Response) -> dict[str, Any]:
    if not resp.content:
        return {}
    try:
        parsed = resp.json()
        return parsed if isinstance(parsed, dict) else {}
    except ValueError:
        return {}


async def _get_panel_auth_headers(force_refresh: bool = False) -> dict[str, str]:
    headers: dict[str, str] = {"Accept": "application/json"}
    if PANEL_API_TOKEN:
        headers["Authorization"] = f"Bearer {PANEL_API_TOKEN}"
        return headers

    if not force_refresh and _PANEL_TOKEN_CACHE.get("token"):
        headers["Authorization"] = f"Bearer {_PANEL_TOKEN_CACHE['token']}"
        return headers

    if PANEL_USERNAME and PANEL_PASSWORD:
        login_paths = ["/api/admin/login", "/api/auth/login", "/api/login"]
        async with httpx.AsyncClient(timeout=15.0) as client:
            for path in login_paths:
                try:
                    resp = await client.post(
                        f"{PANEL_BASE_URL}{path}",
                        json={"username": PANEL_USERNAME, "password": PANEL_PASSWORD},
                    )
                    if resp.status_code < 400:
                        data = _safe_json(resp)
                        nested = data.get("data") if isinstance(data.get("data"), dict) else {}
                        tok = data.get("token") or data.get("access_token") or nested.get("token") or ""
                        if tok:
                            _PANEL_TOKEN_CACHE["token"] = str(tok)
                            headers["Authorization"] = f"Bearer {tok}"
                            return headers
                except httpx.HTTPError as exc:
                    log.debug("Login path %s failed: %s", path, exc)
    return headers


async def test_panel_connection() -> tuple[bool, str]:
    if not PANEL_BASE_URL:
        return False, "آدرس پنل تنظیم نشده است."
    headers = await _get_panel_auth_headers(force_refresh=True)
    probe_paths = ["/api/health", "/api/system/stats", "/api/users", "/api/inbounds", "/"]
    last_err = "عدم پاسخ از سرور"
    async with httpx.AsyncClient(timeout=15.0) as client:
        for path in probe_paths:
            try:
                resp = await client.get(f"{PANEL_BASE_URL}{path}", headers=headers)
                if resp.status_code < 500:
                    return True, f"اتصال به {PANEL_BASE_URL}{path} برقرار شد (کد وضعیت: {resp.status_code})."
                last_err = f"خطای سرور {resp.status_code} در {path}"
            except httpx.HTTPError as exc:
                last_err = str(exc)
    return False, f"خطا در ارتباط با پنل: {last_err}"


async def provision_or_renew_panel_service(order: dict[str, Any]) -> tuple[bool, str, str, str]:
    order_id = int(order["id"])
    user_id = int(order["user_id"])
    days = _to_non_neg_int(order["days"], 30)
    gb = _to_non_neg_int(order["gb"], 30)
    mode = str(order.get("mode") or "new")
    target_uid = str(order.get("target_panel_uid") or "").strip()

    headers = await _get_panel_auth_headers()
    payload = {
        "username": f"u{user_id}_o{order_id}" if mode != "renew" or not target_uid else target_uid,
        "data_limit_gb": gb,
        "expire_days": days,
        "note": f"tg_user:{user_id}|order:{order_id}",
    }

    async with httpx.AsyncClient(timeout=20.0) as client:
        try:
            if mode == "renew" and target_uid:
                renew_endpoints = [
                    f"/api/users/{target_uid}/renew",
                    f"/api/users/{target_uid}",
                ]
                for ep in renew_endpoints:
                    resp = await client.put(f"{PANEL_BASE_URL}{ep}", json=payload, headers=headers)
                    if resp.status_code in (200, 201):
                        data = _safe_json(resp)
                        u_obj = data.get("user") or data.get("data") or data
                        if not isinstance(u_obj, dict):
                            u_obj = {}
                        link = (
                            u_obj.get("subscription_url")
                            or u_obj.get("sub_url")
                            or u_obj.get("link")
                            or ""
                        )
                        return True, target_uid, str(link), "تمدید با موفقیت انجام شد"

            create_endpoints = ["/api/users", "/api/user", "/api/create-user"]
            last_detail = "پاسخ نامعتبر از پنل"
            for ep in create_endpoints:
                resp = await client.post(f"{PANEL_BASE_URL}{ep}", json=payload, headers=headers)
                if resp.status_code in (200, 201):
                    data = _safe_json(resp)
                    u_obj = data.get("user") or data.get("data") or data
                    if not isinstance(u_obj, dict):
                        u_obj = {}
                    uid = str(
                        u_obj.get("id")
                        or u_obj.get("uuid")
                        or u_obj.get("username")
                        or payload["username"]
                    )
                    link = str(
                        u_obj.get("subscription_url")
                        or u_obj.get("sub_url")
                        or u_obj.get("link")
                        or u_obj.get("vless_link")
                        or ""
                    )
                    return True, uid, link, "سرویس ایجاد شد"
                last_detail = f"HTTP {resp.status_code}: {resp.text[:200]}"
            return False, "", "", last_detail
        except httpx.HTTPError as exc:
            return False, "", "", f"خطای شبکه/API: {exc}"


async def fulfill_order_on_panel(context: ContextTypes.DEFAULT_TYPE, order_id: int) -> tuple[bool, str]:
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
        return False, info

    service_name = f"{order['plan_name']} ({order['gb']}GB / {order['days']}d)"
    if not complete_order(order_id, link, panel_uid, service_name, mode=mode):
        return False, "ثبت نهایی سفارش در دیتابیس انجام نشد."

    msg_lines = [
        "✅ سرویس شما با موفقیت فعال شد.",
        f"📦 پلن: {_esc(order['plan_name'])}",
        f"⏳ مدت: {_to_non_neg_int(order['days'], 0)} روز | 💾 حجم: {_to_non_neg_int(order['gb'], 0)} گیگابایت",
    ]
    if panel_uid:
        msg_lines.append(f"🆔 شناسه سرویس: <code>{_esc(panel_uid)}</code>")
    if link:
        msg_lines.append(f"🔗 لینک اشتراک / کانفیگ:\n<code>{_esc(link)}</code>")
    else:
        msg_lines.append("ℹ️ لینک سرویس در پنل ثبت شد؛ در صورت نیاز با پشتیبانی هماهنگ کنید.")

    try:
        await context.bot.send_message(
            chat_id=int(order["user_id"]),
            text="\n".join(msg_lines),
            parse_mode=ParseMode.HTML,
        )
    except TelegramError as exc:
        log.warning("Failed to DM user %s for order %s: %s", order["user_id"], order_id, exc)

    return True, info
        def main_reply_keyboard() -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton("🛒 خرید سرویس"), KeyboardButton("🔄 تمدید سرویس")],
        [KeyboardButton("💰 کیف پول و شارژ"), KeyboardButton("📱 سرویس‌های من")],
        [KeyboardButton("☎️ پشتیبانی"), KeyboardButton("📖 راهنما")],
    ]
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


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
            if len(cb_data.encode("utf-8")) > 64:
                cb_data = f"rnp:{pid}:{_register_uid_ref(context, target_uid)}"
        else:
            cb_data = f"buy:{pid}"
        buttons.append([InlineKeyboardButton(label, callback_data=cb_data)])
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


async def show_plans_menu(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    mode: str = "buy",
    target_uid: str = "",
    target_name: str = "",
) -> None:
    plans = list_active_plans()
    if not plans:
        txt = "در حال حاضر پلن فعالی ثبت نشده است."
        if update.callback_query and update.callback_query.message:
            await update.callback_query.message.reply_text(txt)
        elif update.message:
            await update.message.reply_text(txt)
        return

    if mode == "renew" and target_uid:
        title = f"🔄 انتخاب پلن برای تمدید سرویس ({target_name or target_uid}):"
    else:
        title = "🛒 لطفاً پلن مورد نظر خود را انتخاب کنید:"

    kb = plans_inline_keyboard(context, plans, mode=mode, target_uid=target_uid)
    if update.callback_query and update.callback_query.message:
        await update.callback_query.message.reply_text(title, reply_markup=kb)
    elif update.message:
        await update.message.reply_text(title, reply_markup=kb)


async def show_wallet_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user:
        return
    ensure_user(user.id, user.username or "", user.full_name or "")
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
        if len(cb_data.encode("utf-8")) > 64:
            uid_token = _register_uid_ref(context, raw_uid)
            cb_data = f"rns:{uid_token}"
        label = f"🔄 {str(s['service_name'])[:28]}"
        buttons.append([InlineKeyboardButton(label, callback_data=cb_data)])

    await update.message.reply_text(
        "یکی از سرویس‌های زیر را برای تمدید انتخاب کنید:",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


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

    resolved_uid = resolve_user_service_uid(user.id, target_uid) if mode == "renew" else ""
    if mode == "renew" and not resolved_uid:
        if update.callback_query and update.callback_query.message:
            await update.callback_query.message.reply_text("شناسه سرویس برای تمدید پیدا نشد. لطفاً دوباره تلاش کنید.")
        return

    order_id = create_order(user.id, plan, mode=mode, target_panel_uid=resolved_uid)
    wallet_bal = get_wallet_balance(user.id)
    amount = _to_non_neg_int(plan["price"], 0)
    has_enough = amount > 0 and wallet_bal >= amount

    _reset_user_flow(context)
    context.user_data["state"] = "waiting_order_receipt"
    context.user_data["active_order_id"] = order_id

    txt = (
        f"🧾 سفارش شماره <b>#{order_id}</b> ایجاد شد.\n\n"
        f"📦 پلن: {_esc(plan['name'])}\n"
        f"⏳ مدت: {_to_non_neg_int(plan['days'], 0)} روز | 💾 حجم: {_to_non_neg_int(plan['gb'], 0)} گیگابایت\n"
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

    ensure_user(user.id, user.username or "", user.full_name or "")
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
            f"👤 کاربر: {user.full_name} ({user.id})\n"
            f"💵 مبلغ: {amount:,} تومان"
        )
        await _notify_admins_photo(context, file_id, caption, admin_topup_keyboard(topup_id))
        return

    oid = _to_pos_int(context.user_data.get("active_order_id"))
    if oid is not None:
        order = get_order(oid)
        if not order or int(order["user_id"]) != user.id:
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
                f"👤 کاربر: {user.full_name} ({user.id})\n"
                f"📦 پلن: {order['plan_name']}\n"
                f"💵 مبلغ: {_to_non_neg_int(order['amount'], 0):,} تومان"
            )
            await _notify_admins_photo(context, file_id, caption, admin_order_keyboard(oid))
            return

    await msg.reply_text(
        "برای ارسال رسید، ابتدا یک پلن انتخاب کنید یا از بخش «💰 کیف پول و شارژ» مبلغ شارژ را مشخص کنید."
)
async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.message
    if not user or not msg or not msg.text:
        return

    ensure_user(user.id, user.username or "", user.full_name or "")
    text = msg.text.strip()
    state = context.user_data.get("state", "")

    if state == "waiting_custom_topup":
        digits = text.replace(",", "").replace("٬", "").replace(" ", "")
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
        await msg.reply_text(f"☎️ برای ارتباط با پشتیبانی پیام دهید: {_esc(SUPPORT_USERNAME)}", parse_mode=ParseMode.HTML)
        return

    if text == "📖 راهنما":
        _reset_user_flow(context)
        await help_cmd(update, context)
        return

    await msg.reply_text("لطفاً یکی از گزینه‌های منو را انتخاب کنید.", reply_markup=main_reply_keyboard())


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not update.message:
        return
    _reset_user_flow(context)
    ensure_user(user.id, user.username or "", user.full_name or "")
    await update.message.reply_text(
        f"سلام {_esc(user.first_name or 'کاربر عزیز')} 👋\nبه ربات فروش و مدیریت سرویس خوش آمدید.",
        reply_markup=main_reply_keyboard(),
        parse_mode=ParseMode.HTML,
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    txt = (
        "📖 <b>راهنمای استفاده از ربات:</b>\n"
        "• از دکمه «🛒 خرید سرویس» پلن دلخواه را انتخاب کنید.\n"
        "• می‌توانید از موجودی کیف پول پرداخت کنید یا عکس رسید کارت‌به‌کارت بفرستید.\n"
        "• برای لغو عملیات جاری دستور /cancel را ارسال کنید.\n"
        "• مدیران می‌توانند اتصال به پنل را با /panel_test بررسی کنند."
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


async def _error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("Unhandled exception while processing update: %s", context.error, exc_info=context.error)


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not q or not q.from_user or not q.message:
        return

    try:
        await q.answer()
    except TelegramError:
        pass

    data = q.data or ""
    if ":" not in data:
        return

    user_id = q.from_user.id
    ensure_user(user_id, q.from_user.username or "", q.from_user.full_name or "")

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
        return

    if data.startswith("rnp:"):
        parts = data.split(":", 2)
        if len(parts) == 3:
            pid = _to_pos_int(parts[1])
            puid = _lookup_uid_ref(context, user_id, parts[2].strip())
            if pid is not None and puid:
                await begin_buy(update, context, pid, mode="renew", target_uid=puid)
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
        if order_id is not None:
            order = get_order(order_id)
            if order and int(order["user_id"]) == user_id:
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
        order = get_order(order_id)
        if not order or int(order["user_id"]) != user_id:
            await q.message.reply_text("سفارش یافت نشد.")
            return
        if order["status"] not in ("awaiting_receipt", "pending_review"):
            await q.message.reply_text("این سفارش قابل پرداخت از کیف پول نیست.")
            return

        amt = _to_non_neg_int(order["amount"], 0)
        if amt <= 0 or not adjust_wallet_balance(user_id, -amt):
            await q.message.reply_text("موجودی کیف پول شما کافی نیست.")
            return

        ok, msg_txt = await fulfill_order_on_panel(context, order_id)
        if ok:
            _reset_user_flow(context)
            await q.message.reply_text("✅ پرداخت از کیف پول انجام شد و سرویس شما فعال گردید.")
        else:
            if not adjust_wallet_balance(user_id, amt):
                log.error("CRITICAL: Failed to refund %s to user %s after panel error", amt, user_id)
            await q.message.reply_text(
                f"⚠️ پرداخت انجام شد اما فعال‌سازی در پنل ناموفق بود؛ مبلغ به کیف پول برگشت داده شد.\nعلت: {msg_txt}"
            )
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
            ok, msg_txt = await fulfill_order_on_panel(context, item_id)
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
                try:
                    await context.bot.send_message(
                        chat_id=int(order["user_id"]),
                        text=f"❌ سفارش شماره {item_id} توسط ادمین رد شد.",
                    )
                except TelegramError:
                    pass
            await _safe_edit_caption(q, (q.message.caption or "") + "\n\n❌ رد شد.")
            return

        if action == "adm_top_ok":
            topup = get_topup(item_id)
            if topup and transition_topup_status(item_id, "approved"):
                topup_amt = _to_non_neg_int(topup["amount"], 0)
                if topup_amt > 0:
                    adjust_wallet_balance(int(topup["user_id"]), topup_amt)
                try:
                    await context.bot.send_message(
                        chat_id=int(topup["user_id"]),
                        text=f"✅ شارژ کیف پول به مبلغ {topup_amt:,} تومان تایید و به حساب شما اضافه شد.",
                    )
                except TelegramError:
                    pass
            await _safe_edit_caption(q, (q.message.caption or "") + "\n\n✅ شارژ تایید شد.")
            return

        if action == "adm_top_no":
            topup = get_topup(item_id)
            if topup and transition_topup_status(item_id, "rejected"):
                try:
                    await context.bot.send_message(
                        chat_id=int(topup["user_id"]),
                        text=f"❌ درخواست شارژ کیف پول شماره {item_id} رد شد.",
                    )
                except TelegramError:
                    pass
            await _safe_edit_caption(q, (q.message.caption or "") + "\n\n❌ رد شد.")
            return


def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN تنظیم نشده است.")

    init_db()
    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("support", support_cmd))
    app.add_handler(CommandHandler("cancel", cancel_flow))
    app.add_handler(CommandHandler("panel_test", panel_test_cmd))

    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_error_handler(_error_handler)

    log.info("Bot started.")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
    
