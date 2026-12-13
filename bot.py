
import os
import json
import sqlite3
import logging
from datetime import datetime, timezone

import httpx
from telegram import (
    Update,
    ReplyKeyboardMarkup,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    CopyTextButton,
)
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)
from telegram.error import TelegramError

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("MahiCloudBot")


def _get_env(*names: str, default: str = "") -> str:
    for name in names:
        val = os.getenv(name)
        if val is not None and val.strip() != "":
            return val.strip()
    return default


def _parse_admin_ids() -> set[int]:
    raw = _get_env("ADMIN_IDS", "ADMIN_ID", default="")
    ids: set[int] = set()
    for part in raw.replace(";", ",").split(","):
        p = part.strip()
        if p.isdigit():
            ids.add(int(p))
    return ids


def _parse_plan_prices() -> dict[int, int]:
    raw = _get_env("PLAN_PRICES", default="{}")
    if not raw:
        return {}
    if raw.lstrip().startswith("{"):
        data = json.loads(raw)
        return {int(k): int(v) for k, v in data.items()}
    prices: dict[int, int] = {}
    for item in raw.split(","):
        if ":" in item:
            k, v = item.split(":", 1)
            if k.strip().isdigit() and v.strip().isdigit():
                prices[int(k.strip())] = int(v.strip())
    return prices


BOT_TOKEN = _get_env("BOT_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_TOKEN", "TOKEN")
ADMIN_IDS = _parse_admin_ids()

PANEL_BASE_URL = _get_env(
    "PANEL_BASE_URL",
    "NYX_API_URL",
    default="https://panel.nyxcraft.ir/api/v1",
).rstrip("/")
PANEL_API_TOKEN = _get_env("PANEL_API_TOKEN", "NYX_API_KEY")

PLAN_PRICES = _parse_plan_prices()
DB_PATH = _get_env("DB_PATH", default="bot.db")

PAYMENT_CARD = _get_env("PAYMENT_CARD")
PAYMENT_NAME = _get_env("PAYMENT_NAME")
PAYMENT_NOTE = _get_env(
    "PAYMENT_NOTE",
    default=_get_env("PAYMENT_INFO", default="پس از واریز، عکس رسید را برای همین ربات بفرستید."),
)

BTN_BUY = "🛒 خرید VPN"
BTN_ACCOUNT = "👤 سرویس‌های من"
BTN_WALLET = "💰 کیف پول"
BTN_SUPPORT = "🎧 پشتیبانی"
BTN_HELP = "❓ راهنما"
BTN_CANCEL = "❌ لغو عملیات"

MENU_BUTTONS = {BTN_BUY, BTN_ACCOUNT, BTN_WALLET, BTN_SUPPORT, BTN_HELP, BTN_CANCEL}

KEYBOARD = ReplyKeyboardMarkup(
    [
        [BTN_BUY, BTN_ACCOUNT],
        [BTN_WALLET, BTN_SUPPORT],
        [BTN_HELP, BTN_CANCEL],
    ],
    resize_keyboard=True,
)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def is_admin(user_id: int | None) -> bool:
    return bool(user_id and user_id in ADMIN_IDS)


def is_valid_username(username: str) -> bool:
    return (
        3 <= len(username) <= 32
        and all(c.isascii() and (c.isalnum() or c in "._-") for c in username)
    )


# ======================== DATABASE ========================

def db_conn() -> sqlite3.Connection:
    db_dir = os.path.dirname(os.path.abspath(DB_PATH))
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn


def init_db():
    with db_conn() as db:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT,
                wallet_balance INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                order_type TEXT NOT NULL DEFAULT 'new',
                target_panel_user_id INTEGER,
                plan_id INTEGER NOT NULL,
                plan_name TEXT NOT NULL,
                amount INTEGER NOT NULL,
                username TEXT NOT NULL,
                status TEXT NOT NULL,
                receipt_file_id TEXT,
                panel_user_id INTEGER,
                sub_url TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS wallet_topups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                amount INTEGER NOT NULL,
                status TEXT NOT NULL,
                receipt_file_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        cols = [r["name"] for r in db.execute("PRAGMA table_info(orders)").fetchall()]
        if "order_type" not in cols:
            db.execute("ALTER TABLE orders ADD COLUMN order_type TEXT NOT NULL DEFAULT 'new'")
        if "target_panel_user_id" not in cols:
            db.execute("ALTER TABLE orders ADD COLUMN target_panel_user_id INTEGER")


def register_user(tg_user):
    if not tg_user:
        return
    ts = now_iso()
    with db_conn() as db:
        db.execute(
            """
            INSERT INTO users (user_id, username, full_name, wallet_balance, created_at, last_seen_at)
            VALUES (?, ?, ?, 0, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                full_name = excluded.full_name,
                last_seen_at = excluded.last_seen_at
            """,
            (tg_user.id, tg_user.username, tg_user.full_name, ts, ts),
        )


def get_wallet_balance(user_id: int) -> int:
    with db_conn() as db:
        row = db.execute("SELECT wallet_balance FROM users WHERE user_id=?", (user_id,)).fetchone()
        return int(row["wallet_balance"]) if row else 0


def adjust_wallet_balance(user_id: int, delta: int) -> bool:
    ts = now_iso()
    with db_conn() as db:
        db.execute(
            """
            INSERT INTO users (user_id, wallet_balance, created_at, last_seen_at)
            VALUES (?, 0, ?, ?)
            ON CONFLICT(user_id) DO NOTHING
            """,
            (user_id, ts, ts),
        )
        cur = db.execute(
            """
            UPDATE users
            SET wallet_balance = wallet_balance + ?, last_seen_at = ?
            WHERE user_id = ? AND (wallet_balance + ?) >= 0
            """,
            (delta, ts, user_id, delta),
        )
        return cur.rowcount == 1


def create_order(
    user_id: int,
    plan_id: int,
    plan_name: str,
    amount: int,
    username: str,
    order_type: str = "new",
    target_panel_user_id: int | None = None,
) -> int:
    ts = now_iso()
    with db_conn() as db:
        cur = db.execute(
            """
            INSERT INTO orders (
                user_id, order_type, target_panel_user_id, plan_id, plan_name,
                amount, username, status, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, 'awaiting_receipt', ?, ?)
            """,
            (
                user_id,
                order_type,
                target_panel_user_id,
                plan_id,
                plan_name,
                amount,
                username,
                ts,
                ts,
            ),
        )
        return int(cur.lastrowid)


def get_order(order_id: int):
    with db_conn() as db:
        return db.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()


def get_user_active_awaiting_order(user_id: int):
    with db_conn() as db:
        return db.execute(
            """
            SELECT * FROM orders
            WHERE user_id=? AND status='awaiting_receipt'
            ORDER BY id DESC LIMIT 1
            """,
            (user_id,),
        ).fetchone()


def set_order_receipt(order_id: int, file_id: str):
    with db_conn() as db:
        db.execute(
            """
            UPDATE orders
            SET receipt_file_id=?, status='pending_review', updated_at=?
            WHERE id=?
            """,
            (file_id, now_iso(), order_id),
        )


def claim_order(order_id: int) -> bool:
    with db_conn() as db:
        cur = db.execute(
            """
            UPDATE orders
            SET status='processing', updated_at=?
            WHERE id=? AND status IN ('pending_review', 'awaiting_receipt')
            """,
            (now_iso(), order_id),
        )
        return cur.rowcount == 1


def finish_order(
    order_id: int,
    status: str,
    panel_user_id: int | None = None,
    sub_url: str | None = None,
):
    with db_conn() as db:
        db.execute(
            """
            UPDATE orders
            SET status=?, panel_user_id=?, sub_url=?, updated_at=?
            WHERE id=?
            """,
            (status, panel_user_id, sub_url, now_iso(), order_id),
        )


def create_topup(user_id: int, amount: int) -> int:
    ts = now_iso()
    with db_conn() as db:
        cur = db.execute(
            """
            INSERT INTO wallet_topups (user_id, amount, status, created_at, updated_at)
            VALUES (?, ?, 'awaiting_receipt', ?, ?)
            """,
            (user_id, amount, ts, ts),
        )
        return int(cur.lastrowid)


def get_topup(topup_id: int):
    with db_conn() as db:
        return db.execute("SELECT * FROM wallet_topups WHERE id=?", (topup_id,)).fetchone()


def get_user_active_awaiting_topup(user_id: int):
    with db_conn() as db:
        return db.execute(
            """
            SELECT * FROM wallet_topups
            WHERE user_id=? AND status='awaiting_receipt'
            ORDER BY id DESC LIMIT 1
            """,
            (user_id,),
        ).fetchone()


def set_topup_receipt(topup_id: int, file_id: str):
    with db_conn() as db:
        db.execute(
            """
            UPDATE wallet_topups
            SET receipt_file_id=?, status='pending_review', updated_at=?
            WHERE id=?
            """,
            (file_id, now_iso(), topup_id),
        )


def finish_topup(topup_id: int, status: str):
    with db_conn() as db:
        db.execute(
            """
            UPDATE wallet_topups
            SET status=?, updated_at=?
            WHERE id=?
            """,
            (status, now_iso(), topup_id),
        )


# ======================== PANEL API ========================

class PanelAPIError(Exception):
    pass


CANDIDATE_BASE_URLS = [
    PANEL_BASE_URL,
    "https://panel.nyxcraft.ir/api/v1",
    "https://panel.nyxcraft.ir/api",
    "https://panel.nyxcraft.ir",
]

PLAN_PATHS = ["/plans", "/admin/plans", "/reseller/plans", "/services"]
USERS_PATHS = ["/users", "/admin/users", "/reseller/users"]


def _is_html_login_response(text: str) -> bool:
    low = (text or "").lower()
    return ("<html" in low or "<!doctype html" in low) and (
        "sign in" in low or "login" in low or "ورود" in low
    )


async def panel_request(method: str, path: str, **kwargs):
    if not PANEL_API_TOKEN:
        raise PanelAPIError("توکن پنل (PANEL_API_TOKEN / NYX_API_KEY) تنظیم نشده است.")

    base_headers = kwargs.pop("headers", {})
    base_headers.setdefault("Authorization", f"Bearer {PANEL_API_TOKEN}")
    base_headers.setdefault("X-API-Key", PANEL_API_TOKEN)
    base_headers.setdefault("Accept", "application/json")
    base_headers.setdefault("X-Requested-With", "XMLHttpRequest")

    clean_path = "/" + path.lstrip("/")
    seen_bases: list[str] = []
    for b in CANDIDATE_BASE_URLS:
        nb = (b or "").rstrip("/")
        if nb and nb not in seen_bases:
            seen_bases.append(nb)

    last_error = "پاسخی از پنل دریافت نشد."

    async with httpx.AsyncClient(timeout=25.0, follow_redirects=False) as client:
        for base in seen_bases:
            url = f"{base}{clean_path}"
            try:
                resp = await client.request(method, url, headers=dict(base_headers), **kwargs)
            except httpx.HTTPError as exc:
                last_error = f"خطای ارتباط با {url}: {exc}"
                continue

            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("location", "")
                last_error = f"ریدایرکت ({resp.status_code}) در {url} به مقصد: {loc or 'نامشخص'}"
                continue

            if resp.status_code >= 400:
                if _is_html_login_response(resp.text):
                    last_error = f"صفحه ورود (Sign in) در {url} برگشت (توکن یا دسترسی API رد شد)."
                else:
                    last_error = f"خطای API ({resp.status_code}) در {url}: {resp.text[:250]}"
                continue

            if not resp.content:
                return {}

            try:
                return resp.json()
            except ValueError:
                if _is_html_login_response(resp.text):
                    last_error = f"پاسخ HTML صفحه ورود (Sign in) از {url} دریافت شد."
                else:
                    last_error = f"پاسخ غیر JSON از {url}: {resp.text[:200]}"
                continue

    raise PanelAPIError(last_error)


async def fetch_plans() -> list[dict]:
    errors: list[str] = []
    for p in PLAN_PATHS:
        try:
            data = await panel_request("GET", p)
            if isinstance(data, list):
                return data
            if isinstance(data, dict):
                for key in ("items", "plans", "data", "results"):
                    if isinstance(data.get(key), list):
                        return data[key]
        except PanelAPIError as exc:
            errors.append(str(exc))

    raise PanelAPIError("هیچ‌یک از مسیرهای پلن پاسخ JSON ندادند:\n" + "\n".join(errors[-3:]))


def plan_title(plan: dict) -> str:
    name = plan.get("name") or f"پلن {plan.get('id', '')}"
    days = plan.get("durationDays") or plan.get("days")
    vol = plan.get("dataLimit") or plan.get("volume")
    parts = [str(name)]
    if isinstance(vol, (int, float)) and vol > 0:
        parts.append(f"{vol / (1024**3):.0f}GB")
    if isinstance(days, (int, float)) and days > 0:
        parts.append(f"{int(days)} روز")
    return " | ".join(parts)


async def create_panel_user(order) -> tuple[int | None, str | None, dict]:
    payload = {
        "name": order["username"],
        "planId": int(order["plan_id"]),
        "contactTelegramId": str(order["user_id"]),
    }
    last_exc: Exception | None = None
    res = None
    for u_path in USERS_PATHS:
        try:
            res = await panel_request("POST", u_path, json=payload)
            break
        except PanelAPIError as exc:
            last_exc = exc
    if res is None:
        raise PanelAPIError(str(last_exc) if last_exc else "خطا در ساخت کاربر در پنل.")

    user_obj = res.get("user") if isinstance(res, dict) and isinstance(res.get("user"), dict) else res
    if not isinstance(user_obj, dict):
        user_obj = {}

    panel_user_id = user_obj.get("id")
    if isinstance(panel_user_id, str) and panel_user_id.isdigit():
        panel_user_id = int(panel_user_id)
    elif not isinstance(panel_user_id, int):
        panel_user_id = None

    sub_url = user_obj.get("subUrl") or (res.get("subUrl") if isinstance(res, dict) else None)
    return panel_user_id, sub_url, res if isinstance(res, dict) else {}


async def renew_panel_user(order) -> tuple[int | None, str | None, dict]:
    target_id = order["target_panel_user_id"]
    if not target_id:
        raise PanelAPIError("شناسه سرویس هدف برای تمدید مشخص نیست.")
    payload = {"planId": int(order["plan_id"])}
    last_exc: Exception | None = None
    res = None
    for base_u in USERS_PATHS:
        try:
            res = await panel_request("POST", f"{base_u}/{int(target_id)}/renew", json=payload)
            break
        except PanelAPIError as exc:
            last_exc = exc
    if res is None:
        raise PanelAPIError(str(last_exc) if last_exc else "خطا در تمدید سرویس در پنل.")

    user_obj = res.get("user") if isinstance(res, dict) and isinstance(res.get("user"), dict) else res
    if not isinstance(user_obj, dict):
        user_obj = {}

    sub_url = user_obj.get("subUrl") or (res.get("subUrl") if isinstance(res, dict) else None)
    return int(target_id), sub_url, res if isinstance(res, dict) else {}
    # ======================== PANEL API ========================

class PanelAPIError(Exception):
    pass


CANDIDATE_BASE_URLS = [
    PANEL_BASE_URL,
    "https://panel.nyxcraft.ir/api/v1",
    "https://panel.nyxcraft.ir/api",
    "https://panel.nyxcraft.ir",
]

PLAN_PATHS = ["/plans", "/admin/plans", "/reseller/plans", "/services"]
USERS_PATHS = ["/users", "/admin/users", "/reseller/users"]


def _is_html_login_response(text: str) -> bool:
    low = (text or "").lower()
    return ("<html" in low or "<!doctype html" in low) and (
        "sign in" in low or "login" in low or "ورود" in low
    )


async def panel_request(method: str, path: str, **kwargs):
    if not PANEL_API_TOKEN:
        raise PanelAPIError("توکن پنل (PANEL_API_TOKEN / NYX_API_KEY) تنظیم نشده است.")

    base_headers = kwargs.pop("headers", {})
    base_headers.setdefault("Authorization", f"Bearer {PANEL_API_TOKEN}")
    base_headers.setdefault("X-API-Key", PANEL_API_TOKEN)
    base_headers.setdefault("Accept", "application/json")
    base_headers.setdefault("X-Requested-With", "XMLHttpRequest")

    clean_path = "/" + path.lstrip("/")
    seen_bases: list[str] = []
    for b in CANDIDATE_BASE_URLS:
        nb = (b or "").rstrip("/")
        if nb and nb not in seen_bases:
            seen_bases.append(nb)

    last_error = "پاسخی از پنل دریافت نشد."

    async with httpx.AsyncClient(timeout=25.0, follow_redirects=False) as client:
        for base in seen_bases:
            url = f"{base}{clean_path}"
            try:
                resp = await client.request(method, url, headers=dict(base_headers), **kwargs)
            except httpx.HTTPError as exc:
                last_error = f"خطای ارتباط با {url}: {exc}"
                continue

            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("location", "")
                last_error = f"ریدایرکت ({resp.status_code}) در {url} به مقصد: {loc or 'نامشخص'}"
                continue

            if resp.status_code >= 400:
                if _is_html_login_response(resp.text):
                    last_error = f"صفحه ورود (Sign in) در {url} برگشت (توکن یا دسترسی API رد شد)."
                else:
                    last_error = f"خطای API ({resp.status_code}) در {url}: {resp.text[:250]}"
                continue

            if not resp.content:
                return {}

            try:
                return resp.json()
            except ValueError:
                if _is_html_login_response(resp.text):
                    last_error = f"پاسخ HTML صفحه ورود (Sign in) از {url} دریافت شد."
                else:
                    last_error = f"پاسخ غیر JSON از {url}: {resp.text[:200]}"
                continue

    raise PanelAPIError(last_error)


async def fetch_plans() -> list[dict]:
    errors: list[str] = []
    for p in PLAN_PATHS:
        try:
            data = await panel_request("GET", p)
            if isinstance(data, list):
                return data
            if isinstance(data, dict):
                for key in ("items", "plans", "data", "results"):
                    if isinstance(data.get(key), list):
                        return data[key]
        except PanelAPIError as exc:
            errors.append(str(exc))

    raise PanelAPIError("هیچ‌یک از مسیرهای پلن پاسخ JSON ندادند:\n" + "\n".join(errors[-3:]))


def plan_title(plan: dict) -> str:
    name = plan.get("name") or f"پلن {plan.get('id', '')}"
    days = plan.get("durationDays") or plan.get("days")
    vol = plan.get("dataLimit") or plan.get("volume")
    parts = [str(name)]
    if isinstance(vol, (int, float)) and vol > 0:
        parts.append(f"{vol / (1024**3):.0f}GB")
    if isinstance(days, (int, float)) and days > 0:
        parts.append(f"{int(days)} روز")
    return " | ".join(parts)


async def create_panel_user(order) -> tuple[int | None, str | None, dict]:
    payload = {
        "name": order["username"],
        "planId": int(order["plan_id"]),
        "contactTelegramId": str(order["user_id"]),
    }
    last_exc: Exception | None = None
    res = None
    for u_path in USERS_PATHS:
        try:
            res = await panel_request("POST", u_path, json=payload)
            break
        except PanelAPIError as exc:
            last_exc = exc
    if res is None:
        raise PanelAPIError(str(last_exc) if last_exc else "خطا در ساخت کاربر در پنل.")

    user_obj = res.get("user") if isinstance(res, dict) and isinstance(res.get("user"), dict) else res
    if not isinstance(user_obj, dict):
        user_obj = {}

    panel_user_id = user_obj.get("id")
    if isinstance(panel_user_id, str) and panel_user_id.isdigit():
        panel_user_id = int(panel_user_id)
    elif not isinstance(panel_user_id, int):
        panel_user_id = None

    sub_url = user_obj.get("subUrl") or (res.get("subUrl") if isinstance(res, dict) else None)
    return panel_user_id, sub_url, res if isinstance(res, dict) else {}


async def renew_panel_user(order) -> tuple[int | None, str | None, dict]:
    target_id = order["target_panel_user_id"]
    if not target_id:
        raise PanelAPIError("شناسه سرویس هدف برای تمدید مشخص نیست.")
    payload = {"planId": int(order["plan_id"])}
    last_exc: Exception | None = None
    res = None
    for base_u in USERS_PATHS:
        try:
            res = await panel_request("POST", f"{base_u}/{int(target_id)}/renew", json=payload)
            break
        except PanelAPIError as exc:
            last_exc = exc
    if res is None:
        raise PanelAPIError(str(last_exc) if last_exc else "خطا در تمدید سرویس در پنل.")

    user_obj = res.get("user") if isinstance(res, dict) and isinstance(res.get("user"), dict) else res
    if not isinstance(user_obj, dict):
        user_obj = {}

    sub_url = user_obj.get("subUrl") or (res.get("subUrl") if isinstance(res, dict) else None)
    return int(target_id), sub_url, res if isinstance(res, dict) else {}
    

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return
    try:
        register_user(update.effective_user)
    except sqlite3.Error:
        log.exception("Failed to register user on /start")

    context.user_data.clear()
    await update.message.reply_text(
        "👋 به ربات فروش VPN خوش آمدید.\n\n"
        "از منوی پایین می‌توانید سرویس جدید بخرید، سرویس‌های فعلی را تمدید کنید یا کیف پول خود را شارژ نمایید.",
        reply_markup=KEYBOARD,
    )


async def cancel_flow(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("عملیات لغو شد.", reply_markup=KEYBOARD)


async def show_plans(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    mode: str = "new",
    target_panel_user_id: int | None = None,
    target_name: str | None = None,
):
    msg = update.effective_message
    try:
        plans = await fetch_plans()
    except PanelAPIError as exc:
        await msg.reply_text(f"⚠️ خطا در دریافت پلن‌ها از پنل:\n{exc}", reply_markup=KEYBOARD)
        return

    rows = []
    for p in plans:
        pid = p.get("id")
        if isinstance(pid, str) and pid.isdigit():
            pid = int(pid)
        if not isinstance(pid, int):
            continue
        if pid not in PLAN_PRICES:
            continue
        price = PLAN_PRICES[pid]
        title = plan_title(p)
        cb = (
            f"renew_plan:{pid}:{target_panel_user_id}"
            if mode == "renew" and target_panel_user_id
            else f"buy:{pid}"
        )
        rows.append([InlineKeyboardButton(f"{title} — {price:,} تومان", callback_data=cb)])

    if not rows:
        await msg.reply_text(
            "هیچ پلن فعال یا قیمت‌گذاری‌شده‌ای یافت نشد. متغیر PLAN_PRICES را بررسی کنید.",
            reply_markup=KEYBOARD,
        )
        return

    header = (
        f"🔄 انتخاب پلن برای تمدید سرویس ({target_name or target_panel_user_id}):"
        if mode == "renew"
        else "🛒 پلن مورد نظر خود را انتخاب کنید:"
    )
    await msg.reply_text(header, reply_markup=InlineKeyboardMarkup(rows))


async def begin_buy(update: Update, context: ContextTypes.DEFAULT_TYPE, plan_id: int):
    try:
        plans = await fetch_plans()
        plan = next((p for p in plans if int(p.get("id", -1)) == plan_id), None)
    except (PanelAPIError, ValueError) as exc:
        await update.callback_query.message.reply_text(f"خطا در دریافت اطلاعات پلن: {exc}")
        return

    if not plan or plan_id not in PLAN_PRICES:
        await update.callback_query.message.reply_text("این پلن در حال حاضر قابل خرید نیست.")
        return

    context.user_data.clear()
    context.user_data["buy_plan"] = {
        "id": plan_id,
        "name": plan_title(plan),
        "amount": PLAN_PRICES[plan_id],
    }
    context.user_data["state"] = "waiting_username"
    await update.callback_query.message.reply_text(
        f"پلن انتخابی: {plan_title(plan)}\n"
        f"مبلغ: {PLAN_PRICES[plan_id]:,} تومان\n\n"
        "لطفاً یک نام کاربری انگلیسی (۳ تا ۳۲ کاراکتر؛ حروف انگلیسی، عدد، نقطه، خط تیره و زیرخط) برای سرویس خود وارد کنید:",
        reply_markup=KEYBOARD,
    )


async def finalize_order_payment_options(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    order_id: int,
    title_text: str,
    amount: int,
):
    balance = get_wallet_balance(update.effective_user.id)
    rows = []
    if balance >= amount:
        rows.append([
            InlineKeyboardButton(
                f"💰 پرداخت از کیف پول ({balance:,} تومان)",
                callback_data=f"pay_wallet:{order_id}",
            )
        ])
    if PAYMENT_CARD:
        rows.append([
            InlineKeyboardButton("📋 کپی شماره کارت", copy_text=CopyTextButton(PAYMENT_CARD))
        ])
    rows.append([
        InlineKeyboardButton("📋 کپی مبلغ (تومان)", copy_text=CopyTextButton(str(amount)))
    ])

    card_line = (
        f"شماره کارت: {PAYMENT_CARD}\n"
        if PAYMENT_CARD
        else "شماره کارت هنوز توسط مدیر تنظیم نشده است.\n"
    )
    name_line = f"به نام: {PAYMENT_NAME}\n" if PAYMENT_NAME else ""
    wallet_line = f"موجودی کیف پول شما: {balance:,} تومان\n"

    await update.message.reply_text(
        f"✅ سفارش شماره {order_id} ثبت شد.\n\n"
        f"{title_text}"
        f"مبلغ: {amount:,} تومان\n"
        f"{wallet_line}\n"
        f"{card_line}{name_line}\n{PAYMENT_NOTE}\n\n"
        "در صورت پرداخت کارت‌به‌کارت، عکس رسید را ارسال کنید یا از دکمه کیف پول استفاده کنید.",
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def process_username(update: Update, context: ContextTypes.DEFAULT_TYPE):
    username = (update.message.text or "").strip()
    if not is_valid_username(username):
        await update.message.reply_text(
            "نام کاربری معتبر نیست. فقط حروف انگلیسی، عدد، نقطه، خط تیره و زیرخط؛ ۳ تا ۳۲ کاراکتر."
        )
        return

    plan = context.user_data.get("buy_plan")
    if not plan:
        context.user_data.clear()
        await update.message.reply_text(
            "فرآیند خرید منقضی شد؛ دوباره «🛒 خرید VPN» را بزنید.",
            reply_markup=KEYBOARD,
        )
        return

    order_id = create_order(
        update.effective_user.id,
        plan["id"],
        plan["name"],
        plan["amount"],
        username,
        order_type="new",
    )
    context.user_data.pop("buy_plan", None)
    context.user_data["order_id"] = order_id
    context.user_data["state"] = "waiting_receipt"

    await finalize_order_payment_options(
        update,
        context,
        order_id,
        f"نوع: خرید جدید\nپلن: {plan['name']}\nنام کاربری سرویس: {username}\n",
        plan["amount"],
    )


async def begin_renew_plan(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    plan_id: int,
    panel_user_id: int,
):
    try:
        plans = await fetch_plans()
        plan = next((p for p in plans if int(p.get("id", -1)) == plan_id), None)
    except (PanelAPIError, ValueError) as exc:
        await update.callback_query.message.reply_text(f"خطا در دریافت پلن: {exc}")
        return
           
    if not plan or plan_id not in PLAN_PRICES:
        await update.callback_query.message.reply_text("این پلن برای تمدید در دسترس نیست.")
        return

    amount = PLAN_PRICES[plan_id]
    plan_name = plan_title(plan)
    order_id = create_order(
        update.callback_query.from_user.id,
        plan_id,
        plan_name,
        amount,
        f"user_{panel_user_id}",
        order_type="renew",
        target_panel_user_id=panel_user_id,
    )
    context.user_data["order_id"] = order_id
    context.user_data["state"] = "waiting_receipt"

    balance = get_wallet_balance(update.callback_query.from_user.id)
    rows = []
    if balance >= amount:
        rows.append([
            InlineKeyboardButton(
                f"💰 پرداخت تمدید از کیف پول ({balance:,} تومان)",
                callback_data=f"pay_wallet:{order_id}",
            )
        ])
    if PAYMENT_CARD:
        rows.append([
            InlineKeyboardButton("📋 کپی شماره کارت", copy_text=CopyTextButton(PAYMENT_CARD))
        ])
    rows.append([
        InlineKeyboardButton("📋 کپی مبلغ (تومان)", copy_text=CopyTextButton(str(amount)))
    ])

    card_line = (
        f"شماره کارت: {PAYMENT_CARD}\n"
        if PAYMENT_CARD
        else "شماره کارت هنوز توسط مدیر تنظیم نشده است.\n"
    )
    name_line = f"به نام: {PAYMENT_NAME}\n" if PAYMENT_NAME else ""

    await update.callback_query.message.reply_text(
        f"🔄 سفارش تمدید شماره {order_id} ثبت شد.\n\n"
        f"شناسه سرویس در پنل: {panel_user_id}\n"
        f"پلن تمدید: {plan_name}\n"
        f"مبلغ: {amount:,} تومان\n"
        f"موجودی کیف پول شما: {balance:,} تومان\n\n"
        f"{card_line}{name_line}\n{PAYMENT_NOTE}",
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def show_wallet(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    balance = get_wallet_balance(user_id)
    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("➕ شارژ ۵۰,۰۰۰ تومان", callback_data="topup:50000"),
            InlineKeyboardButton("➕ شارژ ۱۰۰,۰۰۰ تومان", callback_data="topup:100000"),
        ],
        [
            InlineKeyboardButton("➕ شارژ ۲۰۰,۰۰۰ تومان", callback_data="topup:200000"),
            InlineKeyboardButton("✍️ مبلغ دلخواه", callback_data="topup:custom"),
        ],
    ])
    await update.message.reply_text(
        f"💰 کیف پول شما\n\nموجودی فعلی: {balance:,} تومان\n\n"
        "از موجودی کیف پول می‌توانید برای خرید سریع یا تمدید سرویس‌ها استفاده کنید:",
        reply_markup=keyboard,
    )


async def process_custom_topup_amount(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw = (update.message.text or "").replace(",", "").replace("٬", "").strip()
    if not raw.isdigit() or int(raw) < 5000:
        await update.message.reply_text("لطفاً مبلغ معتبر به تومان (حداقل ۵,۰۰۰ تومان) وارد کنید.")
        return
    amount = int(raw)
    context.user_data.pop("state", None)
    await start_topup_flow(update, context, amount)


async def start_topup_flow(update: Update, context: ContextTypes.DEFAULT_TYPE, amount: int):
    msg = update.effective_message
    user_id = update.effective_user.id
    topup_id = create_topup(user_id, amount)
    context.user_data["topup_id"] = topup_id
    context.user_data["state"] = "waiting_topup_receipt"

    rows = []
    if PAYMENT_CARD:
        rows.append([
            InlineKeyboardButton("📋 کپی شماره کارت", copy_text=CopyTextButton(PAYMENT_CARD))
        ])
    rows.append([
        InlineKeyboardButton("📋 کپی مبلغ (تومان)", copy_text=CopyTextButton(str(amount)))
    ])

    card_line = (
        f"شماره کارت: {PAYMENT_CARD}\n"
        if PAYMENT_CARD
        else "شماره کارت هنوز توسط مدیر تنظیم نشده است.\n"
    )
    name_line = f"به نام: {PAYMENT_NAME}\n" if PAYMENT_NAME else ""

    await msg.reply_text(
        f"💳 درخواست شارژ کیف پول شماره {topup_id} ثبت شد.\n"
        f"مبلغ: {amount:,} تومان\n\n"
        f"{card_line}{name_line}\n{PAYMENT_NOTE}",
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def process_receipt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    file_id = None
    if update.message.photo:
        file_id = update.message.photo[-1].file_id
    elif update.message.document and (update.message.document.mime_type or "").startswith("image/"):
        file_id = update.message.document.file_id

    if not file_id:
        await update.message.reply_text("لطفاً تصویر رسید یا فایل تصویر را ارسال کنید.")
        return

    topup_id = context.user_data.get("topup_id")
    topup = get_topup(topup_id) if topup_id else None
    if not topup or topup["status"] != "awaiting_receipt":
        topup = get_user_active_awaiting_topup(user_id)

    if topup and topup["user_id"] == user_id and topup["status"] == "awaiting_receipt":
        set_topup_receipt(topup["id"], file_id)
        context.user_data.clear()
        text = (
            f"💳 درخواست شارژ کیف پول #{topup['id']}\n"
            f"کاربر: {user_id}\n"
            f"مبلغ: {topup['amount']:,} تومان"
        )
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ تأیید شارژ", callback_data=f"topup_approve:{topup['id']}"),
            InlineKeyboardButton("❌ رد شارژ", callback_data=f"topup_reject:{topup['id']}"),
        ]])
        for admin_id in ADMIN_IDS:
            try:
                await context.bot.send_message(admin_id, text, reply_markup=keyboard)
                await context.bot.send_photo(admin_id, file_id, caption=f"رسید شارژ #{topup['id']}")
            except TelegramError:
                log.exception("Failed to notify admin %s about topup", admin_id)
        await update.message.reply_text(
            "✅ رسید شارژ کیف پول ارسال شد. پس از تأیید مدیر، موجودی شما اضافه می‌شود.",
            reply_markup=KEYBOARD,
        )
        return

    order_id = context.user_data.get("order_id")
    order = get_order(order_id) if order_id else None
    if not order or order["status"] != "awaiting_receipt":
        order = get_user_active_awaiting_order(user_id)

    if not order or order["user_id"] != user_id or order["status"] != "awaiting_receipt":
        context.user_data.clear()
        await update.message.reply_text(
            "سفارش یا درخواست شارژ فعالی برای دریافت رسید پیدا نشد.",
            reply_markup=KEYBOARD,
        )
        return

    set_order_receipt(order["id"], file_id)
    context.user_data.clear()

    kind_label = "تمدید سرویس" if order["order_type"] == "renew" else "خرید جدید"
    text = (
        f"🧾 سفارش جدید ({kind_label}) برای بررسی\n"
        f"شماره سفارش: {order['id']}\n"
        f"کاربر: {order['user_id']}\n"
        f"نام/شناسه سرویس: {order['username']} ({order['target_panel_user_id'] or '-'})\n"
        f"پلن: {order['plan_name']}\n"
        f"مبلغ: {order['amount']:,} تومان"
    )
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ تأیید پرداخت و اعمال سرویس", callback_data=f"approve:{order['id']}"),
        InlineKeyboardButton("❌ رد سفارش", callback_data=f"reject:{order['id']}"),
    ]])

    for admin_id in ADMIN_IDS:
        try:
            await context.bot.send_message(admin_id, text, reply_markup=keyboard)
            await context.bot.send_photo(admin_id, file_id, caption=f"رسید سفارش {order['id']}")
        except TelegramError:
            log.exception("Failed to notify admin %s", admin_id)

    await update.message.reply_text(
        "✅ رسید دریافت شد. پس از بررسی مدیر، سرویس به‌صورت خودکار انجام می‌شود.",
        reply_markup=KEYBOARD,
    )


async def my_services(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    try:
        result = await panel_request(
            "GET",
            "/users",
            params={"limit": 100, "contact_telegram_id": str(user_id)},
        )
    except PanelAPIError as exc:
        await update.message.reply_text(f"خطا در دریافت سرویس‌ها از پنل:\n{exc}")
        return

    items = (
        result.get("items", [])
        if isinstance(result, dict)
        else result if isinstance(result, list) else []
    )
    if not items:
        await update.message.reply_text("هنوز سرویسی برای حساب تلگرام شما ثبت نشده است.")
        return

    for item in items[:10]:
        status = "فعال" if item.get("enable", True) else "غیرفعال"
        name = item.get("name", "بدون نام")
        pid = item.get("id", "-")
        lines = [f"👤 {name} | شناسه: {pid} | وضعیت: {status}"]

        used = item.get("usedTraffic") or item.get("trafficUsed")
        total = item.get("dataLimit") or item.get("volume")
        if isinstance(used, (int, float)) and isinstance(total, (int, float)) and total > 0:
            lines.append(f"📊 مصرف: {used / (1024**3):.2f} / {total / (1024**3):.2f} گیگابایت")

        if item.get("subUrl"):
            lines.append(f"🔗 لینک اشتراک:\n{item['subUrl']}")

        buttons = []
        if isinstance(pid, int) and PLAN_PRICES:
            buttons.append([
                InlineKeyboardButton(f"🔄 تمدید {name}", callback_data=f"renew_menu:{pid}:{name}")
            ])

        await update.message.reply_text(
            "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(buttons) if buttons else None,
            disable_web_page_preview=True,
        )


async def support_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    body = update.message.text or update.message.caption or "[رسانه]"
    for admin_id in ADMIN_IDS:
        try:
            await context.bot.send_message(
                admin_id,
                f"🎧 پیام پشتیبانی\n"
                f"کاربر: {user.full_name}\n"
                f"شناسه: {user.id}\n\n"
                f"{body[:3000]}\n\n"
                f"پاسخ: /reply {user.id} متن پاسخ",
            )
            if update.message.photo:
                await context.bot.send_photo(admin_id, update.message.photo[-1].file_id)
            elif update.message.document:
                await context.bot.send_document(admin_id, update.message.document.file_id)
        except TelegramError:
            log.exception("Support delivery failed")

    await update.message.reply_text("پیام شما برای پشتیبانی ارسال شد.", reply_markup=KEYBOARD)


async def reply_to_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ دسترسی ندارید.")
        return

    parts = (update.message.text or "").split(maxsplit=2)
    if len(parts) < 3 or not parts[1].isdigit():
        await update.message.reply_text("فرمت صحیح:\n/reply شناسه_کاربر متن پاسخ")
        return

    target = int(parts[1])
    text = parts[2].strip()
    try:
        await context.bot.send_message(target, f"📩 پاسخ پشتیبانی:\n\n{text}")
        await update.message.reply_text("✅ پاسخ ارسال شد.")
    except TelegramError as exc:
        await update.message.reply_text(f"❌ ارسال پاسخ ناموفق بود: {exc}")


# ======================== ORDER EXECUTION & CALLBACKS ========================

async def execute_approved_order(order_id: int, context: ContextTypes.DEFAULT_TYPE, admin_reply_target=None):
    order = get_order(order_id)
    if not order:
        return False, "سفارش پیدا نشد."

    try:
        if order["order_type"] == "renew":
            panel_user_id, sub_url, _ = await renew_panel_user(order)
            finish_order(order_id, "completed", panel_user_id, sub_url)
            msg_text = (
                f"🔄 تمدید سرویس در سفارش {order_id} با موفقیت انجام شد.\n"
                f"شناسه سرویس پنل: {panel_user_id}"
            )
            if sub_url:
                msg_text += f"\n\n🔗 لینک اشتراک:\n{sub_url}"
        else:
            panel_user_id, sub_url, _ = await create_panel_user(order)
            finish_order(order_id, "completed", panel_user_id, sub_url)
            msg_text = (
                f"🎉 پرداخت سفارش {order_id} تأیید شد و سرویس شما ساخته شد.\n"
                f"نام کاربری: {order['username']}\n"
                f"شناسه پنل: {panel_user_id or 'ثبت شد'}"
            )
            if sub_url:
                msg_text += f"\n\n🔗 لینک اشتراک:\n{sub_url}"
            else:
                msg_text += "\n\nساخت سرویس موفق بود؛ اما لینک اشتراک دریافت نشد. با پشتیبانی تماس بگیرید."

        await context.bot.send_message(
            order["user_id"],
            msg_text,
            disable_web_page_preview=True,
        )
        if admin_reply_target:
            await admin_reply_target.reply_text(
                f"✅ سفارش {order_id} تکمیل شد. شناسه پنل: {panel_user_id}"
            )
        return True, "انجام شد."
    except Exception as exc:
        finish_order(order_id, "pending_review")
        log.exception("Order fulfillment failed for order %s", order_id)
        err_text = f"❌ انجام سفارش {order_id} ناموفق بود و برای بررسی باقی ماند:\n{str(exc)[:1500]}"
        if admin_reply_target:
            await admin_reply_target.reply_text(err_text)
        return False, err_text


async def callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return
    await query.answer()
    data = query.data or ""

    if data.startswith("buy:"):
        try:
            await begin_buy(update, context, int(data.split(":", 1)[1]))
        except ValueError:
            await query.message.reply_text("شناسه پلن نامعتبر است.")
        return

    if data.startswith("renew_menu:"):
        parts = data.split(":", 2)
        if len(parts) == 3 and parts[1].isdigit():
            await show_plans(
                update,
                context,
                mode="renew",
                target_panel_user_id=int(parts[1]),
                target_name=parts[2],
            )
        return

    if data.startswith("renew_plan:"):
        parts = data.split(":", 2)
        if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
            await begin_renew_plan(update, context, int(parts[1]), int(parts[2]))
        return

    if data.startswith("topup:"):
        raw_val = data.split(":", 1)[1]
        if raw_val == "custom":
            context.user_data["state"] = "waiting_topup_amount"
            await query.message.reply_text("مبلغ شارژ مورد نظر را به تومان وارد کنید (مثلاً ۷۵۰۰۰):")
        elif raw_val.isdigit():
            await start_topup_flow(update, context, int(raw_val))
        return

    if data.startswith("pay_wallet:"):
        raw_id = data.split(":", 1)[1]
        if not raw_id.isdigit():
            return
        order_id = int(raw_id)
        order = get_order(order_id)
        if not order or order["user_id"] != query.from_user.id:
            await query.message.reply_text("سفارش پیدا نشد.")
            return
        if order["status"] not in ("awaiting_receipt", "pending_review"):
            await query.message.reply_text("این سفارش قبلاً پردازش شده است.")
            return
        if not adjust_wallet_balance(order["user_id"], -int(order["amount"])):
            await query.message.reply_text("موجودی کیف پول برای پرداخت این سفارش کافی نیست.")
            return

        with db_conn() as db:
            db.execute(
                "UPDATE orders SET status='processing', updated_at=? WHERE id=?",
                (now_iso(), order_id),
            )
        context.user_data.clear()
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text("💰 مبلغ از کیف پول کسر شد؛ در حال فعال‌سازی سرویس...")
        ok, _ = await execute_approved_order(order_id, context, admin_reply_target=None)
        if not ok:
            adjust_wallet_balance(order["user_id"], int(order["amount"]))
            await query.message.reply_text(
                "فعال‌سازی سرویس با خطا مواجه شد و مبلغ به کیف پول شما بازگشت داده شد."
            )
        return

    if data.startswith("topup_approve:") or data.startswith("topup_reject:"):
        if not is_admin(query.from_user.id):
            await query.answer("دسترسی ندارید.", show_alert=True)
            return
        action, raw_id = data.split(":", 1)
        if not raw_id.isdigit():
            return
        topup_id = int(raw_id)
        topup = get_topup(topup_id)
        if not topup:
            await query.message.reply_text("درخواست شارژ پیدا نشد.")
            return
        if topup["status"] != "pending_review":
            await query.message.reply_text("این درخواست شارژ قبلاً بررسی شده است.")
            return

        if action == "topup_reject":
            finish_topup(topup_id, "rejected")
            await query.edit_message_reply_markup(reply_markup=None)
            await query.message.reply_text(f"درخواست شارژ #{topup_id} رد شد.")
            try:
                await context.bot.send_message(
                    topup["user_id"],
                    f"❌ درخواست شارژ کیف پول #{topup_id} رد شد.",
                )
            except TelegramError:
                pass
            return

        finish_topup(topup_id, "approved")
        adjust_wallet_balance(topup["user_id"], int(topup["amount"]))
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text(
            f"✅ شارژ #{topup_id} به مبلغ {topup['amount']:,} تومان تأیید و به حساب کاربر اضافه شد."
        )
        try:
            await context.bot.send_message(
                topup["user_id"],
                f"✅ کیف پول شما به مبلغ {topup['amount']:,} تومان شارژ شد.",
            )
        except TelegramError:
            pass
        return

    if not (data.startswith("approve:") or data.startswith("reject:")):
        return

    if not is_admin(query.from_user.id):
        await query.answer("دسترسی ندارید.", show_alert=True)
        return

    action, raw_id = data.split(":", 1)
    if not raw_id.isdigit():
        return
    order_id = int(raw_id)
    order = get_order(order_id)
    if not order:
        await query.message.reply_text("سفارش پیدا نشد.")
        return

    if action == "reject":
        finish_order(order_id, "rejected")
        try:
            await context.bot.send_message(
                order["user_id"],
                f"❌ سفارش {order_id} توسط مدیر رد شد. برای پیگیری با پشتیبانی تماس بگیرید.",
            )
        except TelegramError:
            pass
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text(f"سفارش {order_id} رد شد.")
        return

    if not claim_order(order_id):
        await query.message.reply_text("این سفارش قبلاً بررسی شده یا در حال پردازش است.")
        return

    await query.edit_message_reply_markup(reply_markup=None)
    await execute_approved_order(order_id, context, admin_reply_target=query.message)


# ======================== ROUTER ========================

async def text_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return
    try:
        register_user(update.effective_user)
    except sqlite3.Error:
        log.exception("Failed to update user activity")

    text = (update.message.text or "").strip()
    if not text:
        return

    if text in MENU_BUTTONS:
        context.user_data.pop("state", None)
        if text == BTN_CANCEL:
            await cancel_flow(update, context)
        elif text == BTN_BUY:
            await show_plans(update, context, mode="new")
        elif text == BTN_ACCOUNT:
            await my_services(update, context)
        elif text == BTN_WALLET:
                        await show_wallet(update, context)
        elif text == BTN_SUPPORT:
            context.user_data["state"] = "support"
            await update.message.reply_text("پیام خود را بفرستید؛ برای خروج /cancel را ارسال کنید.")
        elif text == BTN_HELP:
            await update.message.reply_text(
                "• برای خرید جدید: «🛒 خرید VPN» را بزنید و پس از ثبت نام کاربری، پرداخت یا شارژ را انجام دهید.\n"
                "• برای تمدید سرویس: وارد «👤 سرویس‌های من» شوید و دکمه تمدید را بزنید.\n"
                "• برای پشتیبانی: دکمه «🎧 پشتیبانی» را بزنید."
            )
        return

    state = context.user_data.get("state")
    if state == "waiting_username":
        await process_username(update, context)
    elif state == "waiting_topup_amount":
        await process_custom_topup_amount(update, context)
    elif state == "support":
        context.user_data.pop("state", None)
        await support_message(update, context)
    else:
        await update.message.reply_text("از منوی زیر یک گزینه انتخاب کنید.", reply_markup=KEYBOARD)


async def media_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return
    state = context.user_data.get("state")
    if (
        state in ("waiting_receipt", "waiting_topup_receipt")
        or get_user_active_awaiting_order(update.effective_user.id)
        or get_user_active_awaiting_topup(update.effective_user.id)
    ):
        await process_receipt(update, context)
    elif state == "support":
        context.user_data.pop("state", None)
        await support_message(update, context)


async def admin_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ دسترسی ندارید.")
        return

    with db_conn() as db:
        users_count = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        total_wallet = db.execute("SELECT COALESCE(SUM(wallet_balance), 0) FROM users").fetchone()[0]
        rows = db.execute("SELECT status, COUNT(*) n FROM orders GROUP BY status").fetchall()

    stats = "\n".join(f"• {r['status']}: {r['n']}" for r in rows) or "هنوز سفارشی ثبت نشده است."
    await update.message.reply_text(
        f"⚙️ پنل مدیریت MahiCloudBot\n\n"
        f"👥 تعداد کاربران: {users_count}\n"
        f"💰 مجموع موجودی کیف پول‌ها: {int(total_wallet):,} تومان\n\n"
        f"📦 وضعیت سفارش‌ها:\n{stats}\n\n"
        "برای پاسخ به کاربر: /reply شناسه متن"
    )


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.exception("Unhandled bot error", exc_info=context.error)


def main():
    init_db()
    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("cancel", cancel_flow))
    app.add_handler(CommandHandler("admin", admin_stats))
    app.add_handler(CommandHandler("reply", reply_to_user))
    app.add_handler(CallbackQueryHandler(callbacks))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.ALL, media_router))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_router))
    app.add_error_handler(error_handler)

    log.info("MahiCloudBot started.")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
    
