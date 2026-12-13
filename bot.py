import json
import logging
import os
import sqlite3
from datetime import datetime, timezone

import httpx
from telegram import (
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    Update,
)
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
log = logging.getLogger("NyxBot")


def _env(*names: str, default: str = "") -> str:
    for n in names:
        v = os.getenv(n)
        if v and v.strip():
            return v.strip()
    return default


def _parse_admins() -> set[int]:
    raw = _env("ADMIN_IDS", "ADMIN_ID", default="")
    return {int(x.strip()) for x in raw.replace(";", ",").split(",") if x.strip().isdigit()}


def _parse_prices() -> dict[int, int]:
    raw = _env("PLAN_PRICES", default="{}")
    out: dict[int, int] = {}
    if not raw:
        return out
    try:
        if raw.lstrip().startswith("{"):
            data = json.loads(raw)
            if isinstance(data, dict):
                for k, v in data.items():
                    if str(k).strip().isdigit() and str(v).strip().isdigit():
                        out[int(str(k).strip())] = int(str(v).strip())
            return out
    except ValueError:
        pass
    for part in raw.split(","):
        if ":" in part:
            k, v = part.split(":", 1)
            if k.strip().isdigit() and v.strip().isdigit():
                out[int(k.strip())] = int(v.strip())
    return out


BOT_TOKEN = _env("BOT_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_TOKEN", "TOKEN")
ADMIN_IDS = _parse_admins()

PANEL_BASE_URL = _env(
    "NYX_API_URL",
    "PANEL_BASE_URL",
    default="https://panel.nyxcraft.ir/api/v1",
).rstrip("/")
PANEL_API_TOKEN = _env("NYX_API_KEY", "PANEL_API_TOKEN")

PLANS_PATH = "/" + _env("PANEL_PLANS_PATH", default="/plans").lstrip("/")
USERS_PATH = "/" + _env("PANEL_USERS_PATH", default="/users").lstrip("/")
RENEW_PATH_TPL = _env("PANEL_RENEW_PATH_TEMPLATE", default="/users/{id}/renew")

PLAN_PRICES = _parse_prices()
DB_PATH = _env("DB_PATH", default="bot.db")

PAYMENT_CARD = _env("PAYMENT_CARD")
PAYMENT_NAME = _env("PAYMENT_NAME")
PAYMENT_NOTE = _env(
    "PAYMENT_NOTE",
    default=_env("PAYMENT_INFO", default="پس از واریز، عکس رسید را در همین چت ارسال کنید."),
)
SUPPORT_URL = _env("SUPPORT_URL", "SUPPORT_LINK", default="")

BTN_BUY = "🛒 خرید VPN"
BTN_ORDERS = "👤 سرویس‌های من"
BTN_WALLET = "💰 کیف پول"
BTN_SUPPORT = "🎧 پشتیبانی"
BTN_HELP = "❓ راهنما"
BTN_CANCEL = "❌ لغو عملیات"

KB = ReplyKeyboardMarkup(
    [
        [BTN_BUY, BTN_ORDERS],
        [BTN_WALLET, BTN_SUPPORT],
        [BTN_HELP, BTN_CANCEL],
    ],
    resize_keyboard=True,
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def is_admin(uid: int | None) -> bool:
    return bool(uid and uid in ADMIN_IDS)


def valid_username(name: str) -> bool:
    return 3 <= len(name) <= 32 and all(c.isascii() and (c.isalnum() or c in "._-") for c in name)


# ======================== DB ========================

def conn_db() -> sqlite3.Connection:
    folder = os.path.dirname(os.path.abspath(DB_PATH))
    if folder:
        os.makedirs(folder, exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL;")
    return c


def init_db():
    with conn_db() as db:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT,
                wallet INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                order_type TEXT NOT NULL DEFAULT 'new',
                target_panel_id INTEGER,
                plan_id INTEGER NOT NULL,
                plan_name TEXT NOT NULL,
                amount INTEGER NOT NULL,
                username TEXT NOT NULL,
                status TEXT NOT NULL,
                receipt_id TEXT,
                panel_user_id INTEGER,
                sub_url TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS topups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                amount INTEGER NOT NULL,
                status TEXT NOT NULL,
                receipt_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )


def touch_user(tg_user):
    if not tg_user:
        return
    with conn_db() as db:
        db.execute(
            """
            INSERT INTO users (user_id, username, full_name, wallet, updated_at)
            VALUES (?, ?, ?, 0, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username=excluded.username,
                full_name=excluded.full_name,
                updated_at=excluded.updated_at
            """,
            (tg_user.id, tg_user.username, tg_user.full_name, utc_now()),
        )


def get_wallet(uid: int) -> int:
    with conn_db() as db:
        row = db.execute("SELECT wallet FROM users WHERE user_id=?", (uid,)).fetchone()
        return int(row["wallet"]) if row else 0


def change_wallet(uid: int, delta: int) -> bool:
    with conn_db() as db:
        db.execute(
            "INSERT OR IGNORE INTO users (user_id, wallet, updated_at) VALUES (?, 0, ?)",
            (uid, utc_now()),
        )
        cur = db.execute(
            """
            UPDATE users SET wallet = wallet + ?, updated_at = ?
            WHERE user_id = ? AND (wallet + ?) >= 0
            """,
            (delta, utc_now(), uid, delta),
        )
        return cur.rowcount == 1


def create_order(
    uid: int,
    plan_id: int,
    plan_name: str,
    amount: int,
    username: str,
    order_type: str = "new",
    target_panel_id: int | None = None,
) -> int:
    ts = utc_now()
    with conn_db() as db:
        cur = db.execute(
            """
            INSERT INTO orders (
                user_id, order_type, target_panel_id, plan_id, plan_name,
                amount, username, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'awaiting_receipt', ?, ?)
            """,
            (uid, order_type, target_panel_id, plan_id, plan_name, amount, username, ts, ts),
        )
        return int(cur.lastrowid)


def get_order(oid: int):
    with conn_db() as db:
        return db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()


def get_pending_order(uid: int):
    with conn_db() as db:
        return db.execute(
            "SELECT * FROM orders WHERE user_id=? AND status='awaiting_receipt' ORDER BY id DESC LIMIT 1",
            (uid,),
        ).fetchone()


def list_orders(uid: int, limit: int = 8):
    with conn_db() as db:
        return db.execute(
            "SELECT * FROM orders WHERE user_id=? ORDER BY id DESC LIMIT ?",
            (uid, limit),
        ).fetchall()


def set_order_receipt(oid: int, file_id: str):
    with conn_db() as db:
        db.execute(
            "UPDATE orders SET receipt_id=?, status='pending_review', updated_at=? WHERE id=?",
            (file_id, utc_now(), oid),
        )


def claim_order(oid: int) -> bool:
    with conn_db() as db:
        cur = db.execute(
            """
            UPDATE orders SET status='processing', updated_at=?
            WHERE id=? AND status IN ('awaiting_receipt', 'pending_review')
            """,
            (utc_now(), oid),
        )
        return cur.rowcount == 1


def finish_order(oid: int, status: str, panel_uid: int | None = None, sub_url: str | None = None):
    with conn_db() as db:
        db.execute(
            "UPDATE orders SET status=?, panel_user_id=?, sub_url=?, updated_at=? WHERE id=?",
            (status, panel_uid, sub_url, utc_now(), oid),
        )


def create_topup(uid: int, amount: int) -> int:
    ts = utc_now()
    with conn_db() as db:
        cur = db.execute(
            "INSERT INTO topups (user_id, amount, status, created_at, updated_at) VALUES (?, ?, 'awaiting_receipt', ?, ?)",
            (uid, amount, ts, ts),
        )
        return int(cur.lastrowid)


def get_topup(tid: int):
    with conn_db() as db:
        return db.execute("SELECT * FROM topups WHERE id=?", (tid,)).fetchone()


def get_pending_topup(uid: int):
    with conn_db() as db:
        return db.execute(
            "SELECT * FROM topups WHERE user_id=? AND status='awaiting_receipt' ORDER BY id DESC LIMIT 1",
            (uid,),
        ).fetchone()


def set_topup_receipt(tid: int, file_id: str):
    with conn_db() as db:
        db.execute(
            "UPDATE topups SET receipt_id=?, status='pending_review', updated_at=? WHERE id=?",
            (file_id, utc_now(), tid),
        )


def finish_topup(tid: int, status: str):
    with conn_db() as db:
        db.execute("UPDATE topups SET status=?, updated_at=? WHERE id=?", (status, utc_now(), tid))


# ======================== PANEL API ========================

class PanelError(Exception):
    pass


def _is_login_html(body: str) -> bool:
    low = (body or "").lower()
    return ("<html" in low or "<!doctype html" in low) and any(
        k in low for k in ("sign in", "login", "ورود", "auth")
    )


async def api_req(method: str, path: str, **kwargs):
    if not PANEL_BASE_URL:
        raise PanelError("NYX_API_URL / PANEL_BASE_URL تنظیم نشده است.")
    if not PANEL_API_TOKEN:
        raise PanelError("NYX_API_KEY / PANEL_API_TOKEN تنظیم نشده است.")

    headers = kwargs.pop("headers", {})
    headers.setdefault("Authorization", f"Bearer {PANEL_API_TOKEN}")
    headers.setdefault("Accept", "application/json")

    url = f"{PANEL_BASE_URL}/" + path.lstrip("/")
    async with httpx.AsyncClient(timeout=25.0, follow_redirects=False) as client:
        try:
            r = await client.request(method, url, headers=headers, **kwargs)
        except httpx.HTTPError as exc:
            raise PanelError(f"خطای شبکه به {url}: {exc}") from exc

    if r.status_code in (301, 302, 303, 307, 308):
        raise PanelError(f"ریدایرکت {r.status_code} در {url} به: {r.headers.get('location', '?')}")

    if r.status_code >= 400:
        if _is_login_html(r.text):
            raise PanelError(f"پاسخ {r.status_code} از {url} صفحه ورود (Sign in) است. توکن یا مسیر را چک کنید.")
        raise PanelError(f"خطای {r.status_code} از {url}: {r.text[:300]}")

    if not r.content:
        return {}

    try:
        return r.json()
    except ValueError as exc:
        if _is_login_html(r.text):
            raise PanelError(f"پاسخ غیر JSON از {url} صفحه ورود HTML است.") from exc
        raise PanelError(f"پاسخ غیر JSON از {url}: {r.text[:220]}") from exc


async def fetch_plans() -> list[dict]:
    data = await api_req("GET", PLANS_PATH)
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("items", "plans", "data", "results"):
            if isinstance(data.get(key), list):
                return data[key]
    raise PanelError("ساختار لیست پلن‌ها در پاسخ پنل نامعتبر است.")


def plan_label(p: dict) -> str:
    name = p.get("name") or f"پلن {p.get('id', '')}"
    vol = p.get("dataLimit") or p.get("volume")
    days = p.get("durationDays") or p.get("days")
    parts = [str(name)]
    if isinstance(vol, (int, float)) and vol > 0:
        parts.append(f"{vol / (1024**3):.0f}GB")
    if isinstance(days, (int, float)) and days > 0:
        parts.append(f"{int(days)} روز")
    return " | ".join(parts)


async def provision_order(order) -> tuple[int | None, str | None]:
    if order["order_type"] == "renew":
        target_id = order["target_panel_id"]
        if not target_id:
            raise PanelError("شناسه سرویس برای تمدید وجود ندارد.")
        path = RENEW_PATH_TPL.format(id=int(target_id))
        res = await api_req("POST", path, json={"planId": int(order["plan_id"])})
        u = res.get("user") if isinstance(res, dict) and isinstance(res.get("user"), dict) else res
        sub = (u.get("subUrl") if isinstance(u, dict) else None) or (
            res.get("subUrl") if isinstance(res, dict) else None
        )
        return int(target_id), sub

    res = await api_req(
        "POST",
        USERS_PATH,
        json={
            "name": order["username"],
            "planId": int(order["plan_id"]),
            "contactTelegramId": str(order["user_id"]),
        },
    )
    u = res.get("user") if isinstance(res, dict) and isinstance(res.get("user"), dict) else res
    raw_id = u.get("id") if isinstance(u, dict) else None
    pid = int(raw_id) if isinstance(raw_id, int) or (isinstance(raw_id, str) and raw_id.isdigit()) else None
    sub = (u.get("subUrl") if isinstance(u, dict) else None) or (
        res.get("subUrl") if isinstance(res, dict) else None
    )
    return pid, sub


# ======================== HANDLERS ========================

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return
    touch_user(update.effective_user)
    context.user_data.clear()
    await update.message.reply_text("سلام! خوش آمدید. از منوی زیر گزینه مورد نظر را انتخاب کنید:", reply_markup=KB)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    txt = (
        "• خرید VPN: انتخاب پلن ← وارد کردن نام کاربری انگلیسی ← پرداخت\n"
        "• سرویس‌های من: مشاهده وضعیت سفارش‌ها، لینک اشتراک و تمدید\n"
        "• کیف پول: مشاهده موجودی یا درخواست شارژ"
    )
    if is_admin(update.effective_user.id if update.effective_user else None):
        txt += "\n• ادمین: /panel_test برای تست اتصال به پنل"
    await update.message.reply_text(txt, reply_markup=KB)


async def cmd_support(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    kb = (
        InlineKeyboardMarkup([[InlineKeyboardButton("پشتیبانی", url=SUPPORT_URL)]])
        if SUPPORT_URL.startswith(("http://", "https://", "tg://"))
        else KB
    )
    await update.message.reply_text("برای پشتیبانی پیام خود را ارسال کنید.", reply_markup=kb)


async def cmd_panel_test(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user or not is_admin(update.effective_user.id):
        return
    m = await update.message.reply_
    
