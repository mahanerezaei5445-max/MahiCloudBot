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
log = logging.getLogger("NyxSalesBot")


# ======================== CONFIG ========================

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
    prices: dict[int, int] = {}
    if raw.lstrip().startswith("{"):
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                for k, v in data.items():
                    ks = str(k).strip()
                    vs = str(v).strip()
                    if ks.isdigit() and vs.isdigit():
                        prices[int(ks)] = int(vs)
            return prices
        except ValueError:
            log.warning("Invalid JSON in PLAN_PRICES; falling back to comma format.")
    for item in raw.split(","):
        if ":" in item:
            k, v = item.split(":", 1)
            if k.strip().isdigit() and v.strip().isdigit():
                prices[int(k.strip())] = int(v.strip())
    return prices


BOT_TOKEN = _get_env("BOT_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_TOKEN", "TOKEN")
ADMIN_IDS = _parse_admin_ids()

PANEL_BASE_URL = _get_env(
    "NYX_API_URL",
    "PANEL_BASE_URL",
    default="https://panel.nyxcraft.ir/api/v1",
).rstrip("/")
PANEL_API_TOKEN = _get_env("NYX_API_KEY", "PANEL_API_TOKEN")

PANEL_PLANS_PATH = "/" + _get_env("PANEL_PLANS_PATH", default="/plans").lstrip("/")
PANEL_USERS_PATH = "/" + _get_env("PANEL_USERS_PATH", default="/users").lstrip("/")
PANEL_RENEW_PATH_TEMPLATE = _get_env(
    "PANEL_RENEW_PATH_TEMPLATE",
    default="/users/{id}/renew",
)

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


def _to_int_id(val) -> int | None:
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    if isinstance(val, str) and val.strip().isdigit():
        return int(val.strip())
    return None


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


def get_user_orders(user_id: int, limit: int = 10):
    with db_conn() as db:
        return db.execute(
            """
            SELECT * FROM orders
            WHERE user_id=?
            ORDER BY id DESC LIMIT ?
            """,
            (user_id, limit),
        ).fetchall()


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


def _looks_like_login_html(text: str) -> bool:
    low = (text or "").lower()
    return ("<html" in low or "<!doctype html" in low) and (
        "sign in" in low or "login" in low or "ورود" in low
    )


async def panel_request(method: str, path: str, **kwargs):
    if not PANEL_BASE_URL:
        raise PanelAPIError("آدرس پنل (NYX_API_URL / PANEL_BASE_URL) تنظیم نشده است.")
    if not PANEL_API_TOKEN:
        raise PanelAPIError("توکن پنل (NYX_API_KEY / PANEL_API_TOKEN) تنظیم نشده است.")

    headers = dict(kwargs.pop("headers", {}))
    headers.setdefault("Authorization", f"Bearer {PANEL_API_TOKEN}")
    headers.setdefault("Accept", "application/json")

    clean_path = "/" + path.lstrip("/")
    url = f"{PANEL_BASE_URL}{clean_path}"

    async with httpx.AsyncClient(timeout=25.0, follow_redirects=False) as client:
        try:
            resp = await client.request(method, url, headers=headers, **kwargs)
        except httpx.HTTPError as exc:
            raise PanelAPIError(f"خطای ارتباط با پنل ({url}): {exc}") from exc

    if resp.status_code in (301, 302, 303, 307, 308):
        loc = resp.headers.get("location", "نامشخص")
        raise PanelAPIError(
            f"درخواست به {url} با کد {resp.status_code} به {loc} ریدایرکت شد."
        )

    if resp.status_code >= 400:
        if _looks_like_login_html(resp.text):
            raise PanelAPIError(
                f"سرور در {url} (کد {resp.status_code}) صفحه ورود (Sign in) برگرداند. "
                "توکن API، دسترسی‌ها یا آدرس پایه/مسیر را بررسی کنید."
            )
        raise PanelAPIError(f"خطای API پنل ({resp.status_code}) در {url}: {resp.text[:350]}")

    if not resp.content:
        return {}

    try:
        return resp.json()
    except ValueError as exc:
        if _looks_like_login_html(resp.text):
            raise PanelAPIError(
                f"پاسخ {url} به جای JSON، صفحه ورود HTML (Sign in) است."
            ) from exc
        raise PanelAPIError(f"پاسخ غیر JSON از {url}: {resp.text[:250]}") from exc


async def fetch_plans() -> list[dict]:
    data = await panel_request("GET", PANEL_PLANS_PATH)
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("items", "plans", "data", "results"):
            if isinstance(data.get(key), list):
                return data[key]
    raise PanelAPIError("ساختار لیست پلن‌ها در پاسخ پنل شناسایی نشد.")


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
    res = await panel_request("POST", PANEL_USERS_PATH, json=payload)
    user_obj = res.get("user") if isinstance(res, dict) and isinstance(res.get("user"), dict) else res
    if not isinstance(user_obj, dict):
        user_obj = {}

    panel_user_id = _to_int_id(user_obj.get("id"))
    sub_url = user_obj.get("subUrl") or (res.get("subUrl") if isinstance(res, dict) else None)
    return panel_user_id, sub_url, res if isinstance(res, dict) else {}


async def renew_panel_user(order) -> tuple[int | None, str | None, dict]:
    target_id = _to_int_id(order["target_panel_user_id"])
    if not target_id:
        raise PanelAPIError("شناسه سرویس هدف برای تمدید مشخص نیست.")
    payload = {"planId": int(order["plan_id"])}
    renew_path = PANEL_RENEW_PATH_TEMPLATE.format(id=target_id)
    res = await panel_request("POST", renew_path, json=payload)
    user_obj = res.get("user") if isinstance(res, dict) and isinstance(res.get("user"), dict) else res
    if not isinstance(user_obj, dict):
        user_obj = {}

    sub_url = user_obj.get("subUrl") or (res.get("subUrl") if isinstance(res, dict) else None)
    return target_id, sub_url, res if isinstance(res, dict) else {}
    # ======================== USER & ADMIN FLOWS ========================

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
        "از منوی پایین می‌توانید سرویس جدید بخرید، سرویس‌های خود را مدیریت و تمدید کنید یا کیف پول خود را شارژ نمایید.",
        reply_markup=KEYBOARD,
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    context.user_data.clear()
    text = (
        "📖 راهنمای استفاده از ربات:\n\n"
        "• «🛒 خرید VPN»: انتخاب پلن، وارد کردن نام کاربری انگلیسی و پرداخت.\n"
        "• «👤 سرویس‌های من»: مشاهده سفارش‌ها، لینک اشتراک و تمدید سرویس.\n"
        "• «💰 کیف پول»: مشاهده موجودی یا شارژ حساب با ارسال رسید.\n"
        "• «❌ لغو عملیات»: خروج از مرحله فعلی.\n"
    )
    if is_admin(update.effective_user.id if update.effective_user else None):
        text += "\n🛠 دستورات ادمین:\n/panel_test — تست اتصال به API پنل"
    await update.message.reply_text(text, reply_markup=KEYBOARD)


async def support_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    context.user_data.clear()
    support_link = _get_env("SUPPORT_URL", "SUPPORT_LINK", default="")
    msg = "🎧 برای ارتباط با پشتیبانی، پیام خود را همین‌جا ارسال کنید یا از دکمه زیر استفاده نمایید."
    markup = None
    if support_link.startswith(("http://", "https://", "tg://")):
        markup = InlineKeyboardMarkup([[InlineKeyboardButton("ارتباط با پشتیبانی", url=support_link)]])
    await update.message.reply_text(msg, reply_markup=markup or KEYBOARD)


async def panel_test_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user or not is_admin(update.effective_user.id):
        return
    status_msg = await update.message.reply_text("⏳ در حال تست ارتباط با پنل...")
    try:
        plans = await fetch_plans()
        await status_msg.edit_text(
            f"✅ اتصال به پنل موفق بود!\n"
            f"Base URL: {PANEL_BASE_URL}\n"
            f"Plans Path: {PANEL_PLANS_PATH}\n"
            f"تعداد پلن‌های دریافتی: {len(plans)}"
        )
    except PanelAPIError as exc:
        await status_msg.edit_text(
            f"❌ تست پنل ناموفق بود:\n{exc}\n\n"
            f"Base URL: {PANEL_BASE_URL}\n"
            f"Plans Path: {PANEL_PLANS_PATH}"
        )


async def cancel_flow(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    if update.message:
        await update.message.reply_text("عملیات لغو شد.", reply_markup=KEYBOARD)


async def show_plans(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    mode: str = "new",
    target_panel_user_id: int | None = None,
    target_name: str | None = None,
):
    msg = update.effective_message
    if not msg:
        return
    try:
        plans = await fetch_plans()
    except PanelAPIError as exc:
        await msg.reply_text(f"⚠️ خطا در دریافت پلن‌ها از پنل:\n{exc}", reply_markup=KEYBOARD)
        return

    rows = []
    for p in plans:
        pid = _to_int_id(p.get("id"))
        if pid is None or pid not in PLAN_PRICES:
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


async def show_my_services(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return
    orders = get_user_orders(update.effective_user.id, limit=10)
    if not orders:
        await update.message.reply_text("هنوز هیچ سفارشی ثبت نکرده‌اید.", reply_markup=KEYBOARD)
        return

    for o in orders:
        status_map = {
            "awaiting_receipt": "⏳ در انتظار رسید",
            "pending_review": "🔍 در انتظار تایید ادمین",
            "processing": "⚙️ در حال انجام",
            "completed": "✅ فعال / تکمیل‌شده",
            "rejected": "❌ رد شده",
            "failed": "⚠️ خطا در پنل",
        }
        st = status_map.get(o["status"], o["status"])
        lines = [
            f"📦 سفارش #{o['id']} | {st}",
            f"پلن: {o['plan_name']}",
            f"نام کاربری: {o['username']}",
        ]
        if o["panel_user_id"]:
            lines.append(f"شناسه سرویس در پنل: {o['panel_user_id']}")
        if o["sub_url"]:
            lines.append(f"لینک اشتراک: {o['sub_url']}")

        buttons = []
        if o["status"] == "completed" and o["panel_user_id"]:
            safe_name = str(o["username"]).replace(":", "_")[:24]
            buttons.append([
                InlineKeyboardButton(
                    "🔄 تمدید این سرویس",
                    callback_data=f"renew_select:{o['panel_user_id']}:{safe_name}",
                )
            ])
        await update.message.reply_text(
            "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(buttons) if buttons else None,
        )


async def begin_buy(update: Update, context: ContextTypes.DEFAULT_TYPE, plan_id: int):
    q = update.callback_query
    if not q or not q.message:
        return
    try:
        plans = await fetch_plans()
        plan = next((p for p in plans if _to_int_id(p.get("id")) == plan_id), None)
    except PanelAPIError as exc:
        await q.message.reply_text(f"خطا در دریافت اطلاعات پلن: {exc}")
        return

    if not plan or plan_id not in PLAN_PRICES:
        await q.message.reply_text("این پلن در حال حاضر قابل خرید نیست.")
        return

    context.user_data.clear()
    context.user_data["buy_plan"] = {
        "id": plan_id,
        "name": plan_title(plan),
        "amount": PLAN_PRICES[plan_id],
    }
    context.user_data["state"] = "waiting_username"
    await q.message.reply_text(
        f"پلن انتخابی: {plan_title(plan)}\n"
        f"مبلغ: {PLAN_PRICES[plan_id]:,} تومان\n\n"
        "لطفاً یک نام کاربری انگلیسی (۳ تا ۳۲ کاراکتر؛ حروف انگلیسی، عدد، نقطه، خط تیره و زیرخط) وارد کنید:",
        reply_markup=KEYBOARD,
    )


async def finalize_order_payment_options(
    update: Update,
    order_id: int,
    title_text: str,
    amount: int,
    from_callback: bool = False,
):
    target_msg = update.callback_query.message if from_callback and update.callback_query else update.message
    if not target_msg or not update.effective_user:
        return
    user_id = update.effective_user.id
    balance = get_wallet_balance(user_id)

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
        else "شماره کارت هنوز تنظیم نشده است.\n"
    )
    name_line = f"به نام: {PAYMENT_NAME}\n" if PAYMENT_NAME else ""
    wallet_line = f"موجودی کیف پول شما: {balance:,} تومان\n"

    await target_msg.reply_text(
        f"✅ سفارش شماره {order_id} ثبت شد.\n\n"
        f"{title_text}"
        f"مبلغ: {amount:,} تومان\n"
        f"{wallet_line}\n"
        f"{card_line}{name_line}\n{PAYMENT_NOTE}\n\n"
        "برای پرداخت کارت‌به‌کارت، عکس رسید را ارسال کنید یا از دکمه کیف پول استفاده نمایید.",
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def process_username(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return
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
    context.user_data.clear()
    context.user_data["order_id"] = order_id
    context.user_data["state"] = "waiting_receipt"

    await finalize_order_payment_options(
        update,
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
    q = update.callback_query
    if not q or not q.message or not q.from_user:
        return
    try:
        plans = await fetch_plans()
        plan = next((p for p in plans if _to_int_id(p.get("id")) == plan_id), None)
    except PanelAPIError as exc:
        await q.message.reply_text(f"خطا در دریافت پلن: {exc}")
        return

    if not plan or plan_id not in PLAN_PRICES:
        await q.message.reply_text("این پلن برای تمدید در دسترس نیست.")
        return

    amount = PLAN_PRICES[plan_id]
    plan_name = plan_title(plan)
    order_id = create_order(
        q.from_user.id,
        plan_id,
        plan_name,
        amount,
        f"user_{panel_user_id}",
        order_type="renew",
        target_panel_user_id=panel_user_id,
    )
    context.user_data.clear()
    context.user_data["order_id"] = order_id
    context.user_data["state"] = "waiting_receipt"

    await finalize_order_payment_options(
        update,
        order_id,
        f"نوع: تمدید سرویس\nشناسه سرویس در پنل: {panel_user_id}\nپلن تمدید: {plan_name}\n",
        amount,
        from_callback=True,
    )


async def show_wallet(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return
    balance = get_wallet_balance(update.effective_user.id)
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("➕ شارژ ۵۰,۰۰۰ تومان", callback_data="topup:50000"),
                InlineKeyboardButton("➕ شارژ ۱۰۰,۰۰۰ تومان", callback_data="topup:100000"),
            ],
            [
                InlineKeyboardButton("➕ شارژ ۲۰۰,۰۰۰ تومان", callback_data="topup:200000"),
                InlineKeyboardButton("✏️ مبلغ دلخواه", callback_data="topup:custom"),
            ],
        ]
    )
    await update.message.reply_text(
        f"💰 موجودی فعلی کیف پول شما: {balance:,} تومان\n\n"
        "از موجودی کیف پول می‌توانید برای خرید سریع یا تمدید سرویس استفاده کنید.",
        reply_markup=keyboard,
    )


async def process_custom_topup_amount(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    raw = (update.message.text or "").replace(",", "").replace("٬", "").strip()
    if not raw.isdigit() or int(raw) < 5000:
        await update.message.reply_text("لطفاً مبلغ معتبر به تومان (حداقل ۵,۰۰۰ تومان) وارد کنید:")
        return
    amount = int(raw)
    context.user_data.clear()
    await start_topup_flow(update, context, amount)


async def start_topup_flow(update: Update, context: ContextTypes.DEFAULT_TYPE, amount: int):
    msg = update.effective_message
    if not msg or not update.effective_user:
        return
    user_id = update.effective_user.id
    topup_id = create_topup(user_id, amount)
    context.user_data.clear()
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

    card_line = f"شماره کارت: {PAYMENT_CARD}\n" if PAYMENT_CARD else ""
    name_line = f"به نام: {PAYMENT_NAME}\n" if PAYMENT_NAME else ""

    await msg.reply_text(
        f"💳 درخواست شارژ کیف پول شماره {topup_id} ثبت شد.\n"
        f"مبلغ: {amount:,} تومان\n\n"
        f"{card_line}{name_line}\n{PAYMENT_NOTE}",
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def fulfill_order_on_panel(context: ContextTypes.DEFAULT_TYPE, order_id: int) -> tuple[bool, str]:
    if not claim_order(order_id):
        return False, "این سفارش قبلاً پردازش شده است."

    order = get_order(order_id)
    if not order:
        return False, "سفارش یافت نشد."

    try:
        if order["order_type"] == "renew":
            panel_user_id, sub_url, _ = await renew_panel_user(order)
        else:
            panel_user_id, sub_url, _ = await create_panel_user(order)
    except PanelAPIError as exc:
        finish_order(order_id, "failed")
        return False, str(exc)

    finish_order(order_id, "completed", panel_user_id=panel_user_id, sub_url=sub_url)

    lines = [
        f"🎉 سرویس شما آماده شد! (سفارش #{order_id})",
        f"پلن: {order['plan_name']}",
        f"نام کاربری: {order['username']}",
    ]
    if panel_user_id:
        lines.append(f"شناسه پنل: {panel_user_id}")
    if sub_url:
        lines.append(f"لینک اشتراک:\n{sub_url}")

    try:
        await context.bot.send_message(
            chat_id=order["user_id"],
            text="\n".join(lines),
            reply_markup=KEYBOARD,
        )
    except TelegramError:
        log.exception("Failed to notify user %s for order %s", order["user_id"], order_id)

    return True, "سرویس با موفقیت در پنل انجام شد."


async def notify_admins_order_receipt(context: ContextTypes.DEFAULT_TYPE, order, photo_file_id: str):
    caption = (
        f"🧾 رسید جدید برای سفارش #{order['id']}\n"
        f"کاربر: {order['user_id']}\n"
        f"نوع: {'تمدید' if order['order_type'] == 'renew' else 'خرید جدید'}\n"
        f"پلن: {order['plan_name']}\n"
        f"نام کاربری: {order['username']}\n"
        f"مبلغ: {order['amount']:,} تومان"
    )
    markup = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ تایید و فعال‌سازی", callback_data=f"adm_ord_ok:{order['id']}"),
                InlineKeyboardButton("❌ رد سفارش", callback_data=f"adm_ord_no:{order['id']}"),
            ]
        ]
    )
    for admin_id in ADMIN_IDS:
        try:
            await context.bot.send_photo(
                chat_id=admin_id,
                photo=photo_file_id,
                caption=caption,
                reply_markup=markup,
            )
        except TelegramError:
            log.exception("Failed sending order receipt to admin %s", admin_id)


async def notify_admins_topup_receipt(context: ContextTypes.DEFAULT_TYPE, topup, photo_file_id: str):
    caption = (
        f"🧾 رسید شارژ کیف پول #{topup['id']}\n"
        f"کاربر: {topup['user_id']}\n"
        f"مبلغ: {topup['amount']:,} تومان"
    )
    markup = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ تایید شارژ", callback_data=f"adm_top_ok:{topup['id']}"),
                InlineKeyboardButton("❌ رد شارژ", callback_data=f"adm_top_no:{topup['id']}"),
            ]
        ]
    )
    for admin_id in ADMIN_IDS:
        try:
            await context.bot.send_photo(
                chat_id=admin_id,
                photo=photo_file_id,
                caption=caption,
                reply_markup=markup,
            )
        except TelegramError:
            log.exception("Failed sending topup receipt to admin %s", admin_id)


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.photo or not update.effective_user:
        return

    user_id = update.effective_user.id
    photo_file_id = update.message.photo[-1].file_id
    state = context.user_data.get("state")

    if state == "waiting_topup_receipt":
        topup_id = context.user_data.get("topup_id")
        topup = get_topup(topup_id) if topup_id else get_user_active_awaiting_topup(user_id)
        if not topup or topup["status"] != "awaiting_receipt":
            await update.message.reply_text("درخواست شارژ فعالی برای ثبت رسید یافت نشد.")
            return
        set_topup_receipt(topup["id"], photo_file_id)
        context.user_data.clear()
        await notify_admins_topup_receipt(context, topup, photo_file_id)
        await update.message.reply_text(
            f"✅ رسید شارژ #{topup['id']} ارسال شد و در انتظار تایید ادمین است.",
            reply_markup=KEYBOARD,
        )
        return

    order_id = context.user_data.get("order_id")
    order = get_order(order_id) if order_id else get_user_active_awaiting_order(user_id)
    if not order or order["status"] != "awaiting_receipt":
        await update.message.reply_text(
            "در حال حاضر سفارش فعالی در انتظار رسید ندارید. ابتدا از منو اقدام کنید.",
            reply_markup=KEYBOARD,
        )
        return

    set_order_receipt(order["id"], photo_file_id)
    context.user_data.clear()
    await notify_admins_order_receipt(context, order, photo_file_id)
    await update.message.reply_text(
        f"✅ رسید سفارش #{order['id']} ارسال شد. پس از تایید ادمین، سرویس شما فعال می‌شود.",
        reply_markup=KEYBOARD,
    )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return
    register_user(update.effective_user)
    text = (update.message.text or "").strip()

    if text == BTN_CANCEL:
        await cancel_flow(update, context)
        return
    if text == BTN_BUY:
        context.user_data.clear()
        await show_plans(update, context, mode="new")
        return
    if text == BTN_ACCOUNT:
        context.user_data.clear()
        await show_my_services(update, context)
        return
    if text == BTN_WALLET:
        context.user_data.clear()
        await show_wallet(update, context)
        return
    if text == BTN_SUPPORT:
        await support_cmd(update, context)
        return
    if text == BTN_HELP:
        await help_cmd(update, context)
        return

    state = context.user_data.get("state")
    if state == "waiting_username":
        await process_username(update, context)
    elif state == "waiting_custom_topup":
        await process_custom_topup_amount(update, context)
    else:
        await update.message.reply_text(
            "لطفاً از دکمه‌های منوی پایین استفاده کنید.",
            reply_markup=KEYBOARD,
        )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q or not q.from_user or not q.message:
        return
    await q.answer()
    data = q.data or ""
    user_id = q.from_user.id

    if data.startswith("buy:"):
        plan_id = _to_int_id(data.split(":", 1)[1])
        if plan_id is not None:
            await begin_buy(update, context, plan_id)
        return

        if data.startswith("buy:"):
        plan_id = _to_int_id(data.split(":", 1)[1])
        if plan_id is not None:
            await begin_buy(update, context, plan_id)
        return

    if data.startswith("renew_select:"):
        parts = data.split(":")
        panel_uid = _to_int_id(parts[1]) if len(parts) > 1 else None
        if panel_uid is not None:
            t_name = parts[2] if len(parts) > 2 else str(panel_uid)
            await show_plans(
                update,
                context,
                mode="renew",
                target_panel_user_id=panel_uid,
                target_name=t_name,
            )
        return

    if data.startswith("renew_plan:"):
        parts = data.split(":")
        if len(parts) == 3:
            pid = _to_int_id(parts[1])
            puid = _to_int_id(parts[2])
            if pid is not None and puid is not None:
                await begin_renew_plan(update, context, pid, puid)
        return

    if data.startswith("topup:"):
        val = data.split(":", 1)[1]
        if val == "custom":
            context.user_data.clear()
            context.user_data["state"] = "waiting_custom_topup"
            await q.message.reply_text("مبلغ شارژ مورد نظر را به تومان وارد کنید (حداقل ۵,۰۰۰ تومان):")
        elif val.isdigit():
            await start_topup_flow(update, context, int(val))
        return

    if data.startswith("pay_wallet:"):
        order_id = _to_int_id(data.split(":", 1)[1])
        if order_id is None:
            return
        order = get_order(order_id)
        if not order or order["user_id"] != user_id:
            await q.message.reply_text("سفارش یافت نشد.")
            return
        if order["status"] not in ("awaiting_receipt", "pending_review"):
            await q.message.reply_text("این سفارش قابل پرداخت از کیف پول نیست.")
            return
        amt = int(order["amount"])
        if not adjust_wallet_balance(user_id, -amt):
            await q.message.reply_text("موجودی کیف پول شما کافی نیست.")
            return

        ok, msg_txt = await fulfill_order_on_panel(context, order_id)
        if ok:
            context.user_data.clear()
            await q.message.reply_text("✅ پرداخت از کیف پول انجام شد و سرویس شما فعال گردید.")
        else:
            adjust_wallet_balance(user_id, amt)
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
        item_id = _to_int_id(item_id_s)
        if item_id is None:
            return

        if action == "adm_ord_ok":
            ok, msg_txt = await fulfill_order_on_panel(context, item_id)
            if ok:
                await q.edit_message_caption(
                    caption=(q.message.caption or "") + f"\n\n✅ تایید و فعال شد ({msg_txt})"
                )
            else:
                await q.message.reply_text(f"⚠️ خطا در فعال‌سازی سفارش #{item_id}:\n{msg_txt}")
            return

        if action == "adm_ord_no":
            order = get_order(item_id)
            if order and order["status"] in ("awaiting_receipt", "pending_review"):
                finish_order(item_id, "rejected")
                try:
                    await context.bot.send_message(
                        chat_id=order["user_id"],
                        text=f"❌ سفارش شماره {item_id} توسط ادمین رد شد.",
                    )
                except TelegramError:
                    pass
            await q.edit_message_caption(caption=(q.message.caption or "") + "\n\n❌ رد شد.")
            return

        if action == "adm_top_ok":
            topup = get_topup(item_id)
            if topup and topup["status"] in ("awaiting_receipt", "pending_review"):
                finish_topup(item_id, "approved")
                adjust_wallet_balance(topup["user_id"], int(topup["amount"]))
                try:
                    await context.bot.send_message(
                        chat_id=topup["user_id"],
                        text=f"✅ شارژ کیف پول به مبلغ {topup['amount']:,} تومان تایید و به حساب شما اضافه شد.",
                    )
                except TelegramError:
                    pass
            await q.edit_message_caption(caption=(q.message.caption or "") + "\n\n✅ شارژ تایید شد.")
            return

        if action == "adm_top_no":
            topup = get_topup(item_id)
            if topup and topup["status"] in ("awaiting_receipt", "pending_review"):
                finish_topup(item_id, "rejected")
                try:
                    await context.bot.send_message(
                        chat_id=topup["user_id"],
                        text=f"❌ درخواست شارژ کیف پول شماره {item_id} رد شد.",
                    )
                except TelegramError:
                    pass
            await q.edit_message_caption(caption=(q.message.caption or "") + "\n\n❌ رد شد.")
            return


def main():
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

    log.info("Bot started.")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
            
