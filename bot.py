import asyncio
import json
import logging
import math
import random
import tempfile
import os
import re
import sqlite3
import threading
import time
import uuid as uuid_lib
from datetime import datetime, timezone
from html import escape
from typing import Any

import httpx
from telegram import (
    BotCommand,
    InlineKeyboardButton as _TGInlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import RetryAfter, TelegramError
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)

# ---------------------------- رنگ دکمه‌های شیشه‌ای ----------------------------
# تلگرام برای دکمه‌های شیشه‌ای فیلد style قبول می‌کنه: primary (آبی)، success (سبز)، danger (قرمز).
BUTTON_COLORS_ON = os.getenv("BUTTON_COLORS", "1").strip() not in ("0", "false", "no")


def _load_button_icons() -> dict[str, str]:
    # JSON مثل {"cat:lite": "5123456789012345678"}: شناسه‌ی ایموجی سفارشی برای دکمه‌ی شیشه‌ای
    raw = os.getenv("BUTTON_ICONS", "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except Exception:
        log.warning("BUTTON_ICONS is not valid JSON; ignored")
        return {}


BUTTON_ICONS = _load_button_icons()
_DANGER_WORDS = ("❌", "🚫", "لغو", "حذف", "پاک")
_PRIMARY_WORDS = ("کیف پول", "🏠", "◀️", "بازگشت", "🔙")
_SUCCESS_WORDS = ("✅", "تایید", "پرداخت", "خرید", "🛒", "تمدید", "🔄", "🎁", "🆓", "🎲", "🏷", "👥", "💵", "➕")


def _button_style(text: str, callback: str = "") -> str | None:
    # اول بر اساس نوع دکمه (کلید عددی، دسته، خرید)، بعد بر اساس متن
    if callback.startswith("gb_clr"):
        return "danger"
    if callback.startswith("gb_ok"):
        return "success"
    if callback.startswith("gb_d:") or callback.startswith("gb_back"):
        return "primary"
    if callback.startswith("cat:"):
        return "success" if callback == "cat:lite" else ("primary" if callback in ("cat:limitless", "cat:premium") else None)
    if callback.startswith("buy:"):
        return "success"
    if any(w in text for w in _DANGER_WORDS):
        return "danger"
    if any(w in text for w in _PRIMARY_WORDS):
        return "primary"
    if any(w in text for w in _SUCCESS_WORDS):
        return "success"
    return None


if isinstance(_TGInlineKeyboardButton, type):
    class InlineKeyboardButton(_TGInlineKeyboardButton):  # type: ignore[misc]
        def __init__(self, text: str, *args: Any, **kwargs: Any) -> None:
            cb = str(kwargs.get("callback_data") or "")
            style = _button_style(str(text), cb) if BUTTON_COLORS_ON else None
            icon = BUTTON_ICONS.get(cb) if cb else None
            if style or icon:
                api = dict(kwargs.get("api_kwargs") or {})
                if style:
                    api.setdefault("style", style)
                if icon:
                    api.setdefault("icon_custom_emoji_id", icon)
                kwargs["api_kwargs"] = api
            super().__init__(text, *args, **kwargs)
else:  # حالت تست با کتابخانه‌ی ساختگی
    InlineKeyboardButton = _TGInlineKeyboardButton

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


def price_per_gb(svc: str) -> int:
    return PRICE_PER_GB


def _gb_price_label() -> str:
    return f"{PRICE_PER_GB:,} ت"
MIN_TOPUP = _env_int("MIN_TOPUP", 10000)
CARD_NUMBER = os.getenv("CARD_NUMBER", "0000-0000-0000-0000")
CARD_HOLDER = os.getenv("CARD_HOLDER", "نام صاحب کارت")
SUPPORT_USERNAME = os.getenv("SUPPORT_USERNAME", "@support")
DB_PATH = os.getenv("DB_PATH", "bot.db")

# ------------------------------------------------------------------
# قفل عضویت در کانال
# REQUIRED_CHANNEL: @username کانال یا آی‌دی عددی (-100...). خالی = قفل خاموش
# REQUIRED_CHANNEL_LINK: لینک عضویت (برای کانال خصوصی یا آی‌دی عددی لازم است)
# ربات باید در کانال ادمین باشد تا بتواند عضویت را بررسی کند.
# ------------------------------------------------------------------
def _normalize_channel(raw: str) -> str:
    raw = raw.strip()
    if not raw:
        return ""
    m = re.search(r"t\.me/([A-Za-z0-9_]+)", raw)
    if m:
        return "@" + m.group(1)
    if raw.lstrip("-").isdigit():
        return raw
    return raw if raw.startswith("@") else "@" + raw


REQUIRED_CHANNEL = _normalize_channel(os.getenv("REQUIRED_CHANNEL", "@mahicloud"))
REQUIRED_CHANNEL_LINK = os.getenv("REQUIRED_CHANNEL_LINK", "https://t.me/mahicloud").strip()
CHECK_JOIN_CALLBACK = "chk_join"

PANEL_BASE_URL = re.sub(r"/api(/v1)?/?$", "", os.getenv("PANEL_BASE_URL", "").strip().rstrip("/"))
PANEL_USERNAME = os.getenv("PANEL_USERNAME", "").strip()
PANEL_PASSWORD = os.getenv("PANEL_PASSWORD", "").strip()
PANEL_API_TOKEN = os.getenv("PANEL_API_TOKEN", "").strip()
PANEL_VERIFY_SSL = os.getenv("PANEL_VERIFY_SSL", "1").strip() not in ("0", "false", "False")

# تنظیمات پنل نمایندگی nyxcraft (API v1)
# نوع سرویس: vpn (لینک اشتراک)، proxy (پروکسی تلگرام) یا wg (وایرگارد)
PANEL_SVC = (os.getenv("PANEL_SVC", "vpn") or "vpn").strip().lower()
# انواع سرویسی که مشتری می‌تواند انتخاب کند
SERVICE_LABELS: dict[str, str] = {"vpn": "🛡 VPN"}


def _order_svc(order: dict[str, Any]) -> str:
    s = str(order.get("svc") or "").strip().lower()
    return s if s in SERVICE_LABELS else PANEL_SVC
# تعداد دستگاه همزمان برای هر کاربر (پنل حداکثر 10 قبول می‌کند؛ پیش‌فرض خود پنل 1 است)
PANEL_DEVICES = max(1, min(10, int(float(os.getenv("PANEL_DEVICES", "1") or 1))))

# ---------------- دعوت دوستان (رفرال) ----------------
REF_ENABLED = (os.getenv("REF_ENABLED", "1") or "1").strip().lower() in ("1", "true", "yes", "on")
REF_BATCH = max(1, _env_int("REF_BATCH", 10))            # هر چند دعوت موفق = یک هدیه
REF_GIFT_GB = max(1, _env_int("REF_GIFT_GB", 20))        # حجم هر هدیه (گیگ)
REF_HINT = f"با هر {REF_BATCH:,} دعوت موفق، {REF_GIFT_GB:,} گیگ رایگان بگیر."  # از متغیرهای بالا ساخته می‌شود
REF_GIFT_DAYS = max(0, _env_int("REF_GIFT_DAYS", 30))    # مدت هدیه (روز)؛ ۰ = بدون انقضا
REF_CLAIM_CALLBACK = "ref_claim"
REF_BUTTON_TEXT = "🎁 دعوت دوستان"
GIFT_CARD_BUTTON = "🎁 کارت هدیه"
ADMIN_PANEL_BUTTON = "⚙️ مدیریت"
FREE_TEST_BUTTON = "🆓 تست رایگان"
FREE_SUB_BUTTON = "🎁 اشتراک رایگان"
FREE_TEST_GB = 0.2
FREE_TEST_DAYS = 1
# بازی تاس: عدد ۶ جایزه داره، هر چند روز یک بار
DICE_WIN_VALUE = 6
DICE_GB = 0.5
DICE_DAYS = 2
DICE_COOLDOWN_DAYS = 3
GIFT_MAX_FAILS = 5
# اگه ۰ باشه، دکمه‌ی کارت هدیه فقط برای مدیران دیده میشه؛ اگه ۱ باشه برای همه
GIFT_CARD_PUBLIC = (os.getenv("GIFT_CARD_PUBLIC", "0") or "0").strip().lower() in ("1", "true", "yes", "on")
GIFT_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

# ---- هشدار مصرف و انقضا، پشتیبان‌گیری، حالت تعمیر ----
USAGE_WARN_PERCENT = max(1, min(100, _env_int("USAGE_WARN_PERCENT", 80)))
EXPIRY_WARN_DAYS = max(0, _env_int("EXPIRY_WARN_DAYS", 2))
CHECK_INTERVAL_SEC = max(60, _env_int("CHECK_INTERVAL_SEC", 3600))
BACKUP_INTERVAL_SEC = max(3600, _env_int("BACKUP_INTERVAL_SEC", 86400))
ANNOUNCE_CHAT = (os.getenv("ANNOUNCE_CHAT", "") or REQUIRED_CHANNEL or "").strip()
MAINTENANCE_DEFAULT_MIN = max(1, _env_int("MAINTENANCE_DEFAULT_MIN", 10))
# اعلان خودکار موقع ری‌استارت/آپدیت (فقط کانال). 0 = خاموش؛ دستی /maintenance همچنان کار می‌کند
AUTO_ANNOUNCE = (os.getenv("AUTO_ANNOUNCE", "0") or "0").strip().lower() in ("1", "true", "yes", "on")
INACTIVE_DAYS = max(1, _env_int("INACTIVE_DAYS", 3))

# ---- سطح خریدار و تخفیف ----
# هر سطح: [نام، حداقل مجموع خرید موفق (تومان)، درصد تخفیف]. می‌شه با متغیر DISCOUNT_TIERS (JSON) عوض کرد.
def _load_tiers() -> list[tuple[str, int, int]]:
    data: Any = [["برنز", 300000, 3], ["نقره‌ای", 1000000, 5], ["طلایی", 3000000, 10]]
    raw = os.getenv("DISCOUNT_TIERS", "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                data = parsed
        except (ValueError, TypeError):
            log.warning("DISCOUNT_TIERS is not valid JSON; using defaults")
    tiers: list[tuple[str, int, int]] = []
    for item in data:
        try:
            name, threshold, pct = str(item[0]), int(item[1]), int(item[2])
        except (IndexError, TypeError, ValueError):
            continue
        if threshold >= 0 and 0 < pct <= 90:
            tiers.append((name, threshold, pct))
    return sorted(tiers, key=lambda t: t[1])


DISCOUNT_TIERS = _load_tiers()
DISCOUNT_BUTTON = "🏷 کد تخفیف"
TIER_BUTTON = "🏅 سطح و تخفیف من"
QUIZ_CALLBACK_PREFIX = "quiz:"
SEP = "┈" * 18  # جداکننده‌ی بخش‌های پیام
ACCOUNT_BUTTON = "👤 حساب کاربری"
TUTORIAL_BUTTON = "📚 آموزش و اپلیکیشن‌ها"
# لینک دانلود اپلیکیشن‌ها: JSON مثل [["V2rayNG","https://..."],["V2Box","https://..."]]
def _load_app_links() -> list[tuple[str, str]]:
    raw = os.getenv("APP_LINKS", "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        log.warning("APP_LINKS is not valid JSON; ignored")
        return []
    out: list[tuple[str, str]] = []
    for item in data if isinstance(data, list) else []:
        try:
            label, url = str(item[0]).strip(), str(item[1]).strip()
        except (IndexError, TypeError):
            continue
        if label and url.startswith("https://"):
            out.append((label, url))
    return out


APP_LINKS = _load_app_links()
TUTORIAL_URL = (os.getenv("TUTORIAL_URL", "") or "").strip()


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


def _to_gb_value(value: Any, default: float = 1) -> float | int:
    """حجم بر حسب گیگ؛ عدد صحیح برمی‌گرداند، یا اعشاری (مثل ۰.۲) اگه لازم باشه."""
    try:
        if value is None or isinstance(value, bool):
            return default
        f = float(str(value).strip())
        if f < 0:
            return default
        return int(f) if f == int(f) else round(f, 3)
    except (ValueError, TypeError):
        return default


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
        "gb_svc",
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

                CREATE TABLE IF NOT EXISTS referrals (
                    referred_id INTEGER PRIMARY KEY,
                    referrer_id INTEGER NOT NULL,
                    created_at INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS ref_pending (
                    user_id INTEGER PRIMARY KEY,
                    referrer_id INTEGER NOT NULL,
                    created_at INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS gifts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    gb INTEGER NOT NULL DEFAULT 0,
                    days INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS gift_codes (
                    code TEXT PRIMARY KEY,
                    amount INTEGER NOT NULL,
                    created_by INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL DEFAULT 0,
                    used_by INTEGER NOT NULL DEFAULT 0,
                    used_at INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS admin_receipt_msgs (
                    item_key TEXT NOT NULL,
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    caption TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (item_key, chat_id)
                );

                CREATE INDEX IF NOT EXISTS idx_referrals_referrer ON referrals(referrer_id);
                CREATE INDEX IF NOT EXISTS idx_gifts_user ON gifts(user_id);
                CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id);
                CREATE INDEX IF NOT EXISTS idx_services_user ON services(user_id);
                """
            )
            conn.commit()
        finally:
            conn.close()


def _migrate_db() -> None:
    """افزودن ستون‌های جدید به دیتابیس‌های قدیمی"""
    with _DB_LOCK:
        conn = _connect()
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(orders)").fetchall()}
            if "svc" not in cols:
                conn.execute("ALTER TABLE orders ADD COLUMN svc TEXT NOT NULL DEFAULT 'vpn'")
                conn.commit()
            pcols = {r[1] for r in conn.execute("PRAGMA table_info(plans)").fetchall()}
            if "category" not in pcols:
                conn.execute("ALTER TABLE plans ADD COLUMN category TEXT NOT NULL DEFAULT 'lite'")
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


# ---------------------------- کارت هدیه ----------------------------
def _new_gift_code() -> str:
    import secrets
    return "GC-" + "".join(secrets.choice(GIFT_CODE_ALPHABET) for _ in range(12))


def create_gift_codes(amount: int, count: int, created_by: int) -> list[str]:
    codes: list[str] = []
    with _DB_LOCK:
        conn = _connect()
        try:
            now = int(time.time())
            for _ in range(count):
                for _attempt in range(5):
                    code = _new_gift_code()
                    try:
                        conn.execute(
                            "INSERT INTO gift_codes (code, amount, created_by, created_at) VALUES (?, ?, ?, ?)",
                            (code, amount, created_by, now),
                        )
                        codes.append(code)
                        break
                    except sqlite3.IntegrityError:
                        continue
            conn.commit()
        except sqlite3.Error:
            conn.rollback()
            log.exception("create_gift_codes failed")
            return []
        finally:
            conn.close()
    return codes


def redeem_gift_code(code: str, user_id: int) -> tuple[bool, int, str]:
    """کد را برای اولین نفری که بزند ثبت و مبلغش را به کیف پول اضافه می‌کند (یک تراکنش)."""
    with _DB_LOCK:
        conn = _connect()
        try:
            cur = conn.execute(
                "UPDATE gift_codes SET used_by = ?, used_at = ? WHERE code = ? AND used_by = 0",
                (user_id, int(time.time()), code),
            )
            if cur.rowcount != 1:
                conn.rollback()
                exists = conn.execute("SELECT used_by FROM gift_codes WHERE code = ?", (code,)).fetchone()
                if exists is None:
                    return False, 0, "این کارت هدیه معتبر نیست."
                return False, 0, "این کارت هدیه قبلاً استفاده شده است."
            row = conn.execute("SELECT amount FROM gift_codes WHERE code = ?", (code,)).fetchone()
            amount = int(row["amount"])
            conn.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?", (amount, user_id))
            conn.commit()
            return True, amount, ""
        except sqlite3.Error:
            conn.rollback()
            log.exception("redeem_gift_code failed")
            return False, 0, "خطا در ثبت کد؛ دوباره تلاش کنید."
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
def create_order(
    user_id: int,
    plan_data: dict[str, Any],
    mode: str = "new",
    target_panel_uid: str = "",
    svc: str = "vpn",
) -> int:
    with _DB_LOCK:
        conn = _connect()
        try:
            cur = conn.execute(
                "INSERT INTO orders (user_id, plan_id, plan_name, gb, days, amount, status, mode, "
                "target_panel_uid, created_at, svc) VALUES (?, ?, ?, ?, ?, ?, 'awaiting_receipt', ?, ?, ?, ?)",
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
                    svc if svc in SERVICE_LABELS else "vpn",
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


# ---------------------------- دعوت دوستان ----------------------------
_REF_CLAIMING: set[int] = set()


def _ref_from_start_text(text: str) -> int:
    """از متن «/start ref_123» شناسه معرف را برمی‌گرداند؛ در غیر این صورت ۰."""
    parts = (text or "").split(maxsplit=1)
    if len(parts) == 2 and parts[0].split("@")[0] == "/start":
        raw = parts[1].strip()
        if raw.startswith("ref_") and raw[4:].isdigit():
            return int(raw[4:])
    return 0


def user_exists(user_id: int) -> bool:
    with _DB_LOCK:
        conn = _connect()
        try:
            return conn.execute("SELECT 1 FROM users WHERE user_id = ?", (user_id,)).fetchone() is not None
        finally:
            conn.close()


def save_ref_pending(user_id: int, referrer_id: int) -> None:
    """کاربری که هنوز عضو کانال نیست و با لینک دعوت آمده را موقتاً ثبت می‌کند."""
    with _DB_LOCK:
        conn = _connect()
        try:
            conn.execute(
                "INSERT OR IGNORE INTO ref_pending (user_id, referrer_id, created_at) VALUES (?, ?, ?)",
                (user_id, referrer_id, int(time.time())),
            )
            conn.commit()
        finally:
            conn.close()


def pop_ref_pending(user_id: int) -> int:
    with _DB_LOCK:
        conn = _connect()
        try:
            row = conn.execute("SELECT referrer_id FROM ref_pending WHERE user_id = ?", (user_id,)).fetchone()
            conn.execute("DELETE FROM ref_pending WHERE user_id = ?", (user_id,))
            conn.commit()
            return int(row["referrer_id"]) if row else 0
        finally:
            conn.close()


def credit_referral(referred_id: int, referrer_id: int) -> bool:
    """ثبت یک دعوت موفق. هر کاربر فقط یک‌بار و فقط برای یک معرف حساب می‌شود."""
    if referred_id == referrer_id:
        return False
    with _DB_LOCK:
        conn = _connect()
        try:
            if not conn.execute("SELECT 1 FROM users WHERE user_id = ?", (referrer_id,)).fetchone():
                return False
            cur = conn.execute(
                "INSERT OR IGNORE INTO referrals (referred_id, referrer_id, created_at) VALUES (?, ?, ?)",
                (referred_id, referrer_id, int(time.time())),
            )
            conn.commit()
            return cur.rowcount == 1
        except sqlite3.Error:
            conn.rollback()
            log.exception("credit_referral failed (referred=%s, referrer=%s)", referred_id, referrer_id)
            return False
        finally:
            conn.close()


def referral_stats(user_id: int) -> tuple[int, int, int]:
    """(تعداد دعوت موفق، تعداد هدیه‌های ثبت‌شده، تعداد هدیه‌ی قابل دریافت)"""
    with _DB_LOCK:
        conn = _connect()
        try:
            total = conn.execute("SELECT COUNT(*) FROM referrals WHERE referrer_id = ?", (user_id,)).fetchone()[0]
            used = conn.execute(
                "SELECT COUNT(*) FROM gifts WHERE user_id = ? AND status != 'failed'", (user_id,)
            ).fetchone()[0]
        finally:
            conn.close()
    return int(total), int(used), max(0, int(total) // REF_BATCH - int(used))


def reserve_referral_gift(user_id: int) -> int:
    """اگر هدیه‌ی آماده باشد، یک رکورد هدیه می‌سازد و شناسه‌اش را برمی‌گرداند (در یک تراکنش)."""
    with _DB_LOCK:
        conn = _connect()
        try:
            total = conn.execute("SELECT COUNT(*) FROM referrals WHERE referrer_id = ?", (user_id,)).fetchone()[0]
            used = conn.execute(
                "SELECT COUNT(*) FROM gifts WHERE user_id = ? AND status != 'failed'", (user_id,)
            ).fetchone()[0]
            if int(total) // REF_BATCH - int(used) < 1:
                return 0
            cur = conn.execute(
                "INSERT INTO gifts (user_id, gb, days, status, created_at) VALUES (?, ?, ?, 'pending', ?)",
                (user_id, REF_GIFT_GB, REF_GIFT_DAYS, int(time.time())),
            )
            conn.commit()
            return int(cur.lastrowid or 0)
        except sqlite3.Error:
            conn.rollback()
            log.exception("reserve_referral_gift failed for user %s", user_id)
            return 0
        finally:
            conn.close()


def finish_referral_gift(gift_id: int, user_id: int, ok: bool, panel_uid: str = "",
                         link: str = "", service_name: str = "") -> None:
    with _DB_LOCK:
        conn = _connect()
        try:
            conn.execute("UPDATE gifts SET status = ? WHERE id = ?", ("done" if ok else "failed", gift_id))
            if ok:
                conn.execute(
                    "INSERT INTO services (user_id, panel_uid, service_name, config_link, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (user_id, panel_uid, service_name, link or "", int(time.time())),
                )
            conn.commit()
        except sqlite3.Error:
            conn.rollback()
            log.exception("finish_referral_gift failed for gift %s", gift_id)
        finally:
            conn.close()


async def claim_referral_gift(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> tuple[bool, str]:
    if user_id in _REF_CLAIMING:
        return False, "درخواست قبلی شما در حال پردازش است؛ چند لحظه صبر کنید."
    _REF_CLAIMING.add(user_id)
    try:
        gift_id = reserve_referral_gift(user_id)
        if not gift_id:
            return False, "هنوز هدیه‌ای برای دریافت ندارید."
        order = {
            "id": gift_id,
            "user_id": user_id,
            "gb": REF_GIFT_GB,
            "days": REF_GIFT_DAYS,
            "mode": "new",
            "svc": "vpn",
            "plan_name": "هدیه دعوت دوستان",
            "target_panel_uid": "",
        }
        ok, panel_uid, link, info = await provision_or_renew_panel_service(order)
        if not ok:
            finish_referral_gift(gift_id, user_id, False)
            log.error("Referral gift provision failed (gift=%s, user=%s): %s", gift_id, user_id, info)
            return False, "ساخت هدیه ناموفق بود. لطفاً بعداً دوباره تلاش کنید یا با پشتیبانی هماهنگ کنید."

        service_name = f"هدیه دعوت ({REF_GIFT_GB}GB | {_format_time_limit(REF_GIFT_DAYS)})"
        finish_referral_gift(gift_id, user_id, True, panel_uid, link, service_name)

        lines = [
            "🎁 هدیه‌ی دعوت دوستان فعال شد.",
            f"💾 حجم: {REF_GIFT_GB:,} گیگابایت",
            f"🕒 زمان: {_format_time_limit(REF_GIFT_DAYS)}",
        ]
        if panel_uid:
            lines.append(f"🆔 شناسه سرویس: <code>{_esc(panel_uid)}</code>")
        if link:
            lines.append(f"🔗 لینک اشتراک / کانفیگ:\n<code>{_esc(link)}</code>")
        else:
            lines.append("ℹ️ لینک سرویس ثبت شد. اگه لینک رو پیدا نکردی، با پشتیبانی هماهنگ کن.")
        try:
            await context.bot.send_message(chat_id=user_id, text="\n".join(lines), parse_mode=ParseMode.HTML)
        except TelegramError as exc:
            log.warning("Could not DM referral gift to %s: %s", user_id, exc)
        return True, ""
    finally:
        _REF_CLAIMING.discard(user_id)


async def _maybe_credit_referral(update: Update, context: ContextTypes.DEFAULT_TYPE, user_id: int) -> None:
    """برای کاربری که عضو کانال است: اگر با لینک دعوت آمده و قبلاً ثبت نشده، دعوت را حساب می‌کند."""
    if not REF_ENABLED:
        return
    pending = pop_ref_pending(user_id)
    text = update.message.text if update.message and update.message.text else ""
    ref = pending or _ref_from_start_text(text)
    if not ref or ref == user_id or user_exists(user_id):
        return
    if not credit_referral(user_id, ref):
        return
    total, _, ready = referral_stats(ref)
    note = f"🎉 یک نفر با لینک دعوت شما وارد ربات شد.\n👥 تعداد دعوت‌های موفق شما: {total:,}"
    if ready:
        note += f"\n🎁 هدیه‌ی آماده برای دریافت دارید؛ از منوی «{REF_BUTTON_TEXT}» دریافتش کنید."
    try:
        await context.bot.send_message(chat_id=ref, text=note)
    except TelegramError as exc:
        log.info("Could not notify referrer %s: %s", ref, exc)


async def show_referral_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.message or (update.callback_query.message if update.callback_query else None)
    if not user or not msg:
        return
    total, used, ready = referral_stats(user.id)
    left = REF_BATCH - (total % REF_BATCH)
    bot_username = (context.bot.username or "").strip()
    link = f"https://t.me/{bot_username}?start=ref_{user.id}"
    text = (
        f"🎁 <b>دعوت دوستان</b>\n\n"
        f"با هر {REF_BATCH:,} نفر که با لینک شما وارد ربات شوند، "
        f"{REF_GIFT_GB:,} گیگ هدیه می‌گیرید.\n\n"
        f"👥 دعوت‌های موفق: {total:,}\n"
        f"🎁 هدیه‌های دریافت‌شده: {used:,}\n"
        f"✅ هدیه‌ی قابل دریافت: {ready:,}\n"
        f"⏳ تا هدیه‌ی بعدی: {left:,} نفر\n\n"
        f"🔗 لینک دعوت شما:\n<code>{_esc(link)}</code>\n\n"
        "💡 دعوت وقتی ثبت می‌شه که نفر دعوت‌شده از این لینک وارد ربات بشه و عضو کانال هم باشه."
    )
    markup = None
    if ready:
        markup = InlineKeyboardMarkup([[InlineKeyboardButton("🎁 دریافت هدیه", callback_data=REF_CLAIM_CALLBACK)]])
    await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)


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


def _panel_error_text(resp: httpx.Response) -> str:
    """متن فارسی خطا را از JSON پنل ({error, message}) می‌خواند."""
    try:
        body = resp.json()
    except ValueError:
        return resp.text[:200].replace("\n", " ")
    if isinstance(body, dict):
        msg = str(body.get("message") or "").strip()
        code = str(body.get("error") or "").strip()
        if msg:
            return f"{msg} [{code}]" if code else msg
    return resp.text[:200].replace("\n", " ")


async def _panel_request(
    method: str,
    endpoints: list[str],
    payload: dict[str, Any] | None = None,
    timeout: float = 20.0,
    allow_empty: bool = False,
    headers: dict[str, str] | None = None,
) -> tuple[bool, int, dict[str, Any], str]:
    """خروجی: (موفق؟، status code، داده JSON، متن خطا)

    جواب ۲۰۰ که HTML باشد (مثلاً صفحه وب پنل) یا خالی ({}) «موفق» حساب نمی‌شود،
    مگر allow_empty=True باشد.
    """
    if not PANEL_BASE_URL:
        return False, 0, {}, "آدرس پنل (PANEL_BASE_URL) تنظیم نشده است."
    if not PANEL_API_TOKEN:
        return False, 0, {}, "کلید API پنل (PANEL_API_TOKEN) تنظیم نشده است."

    last_err = "پاسخی از پنل دریافت نشد."
    last_status = 0
    try:
        async with httpx.AsyncClient(timeout=timeout, verify=PANEL_VERIFY_SSL) as client:
            req_headers = {"Accept": "application/json", "Authorization": f"Bearer {PANEL_API_TOKEN}"}
            if headers:
                req_headers.update(headers)

            for path in endpoints:
                url = f"{PANEL_BASE_URL}{path}"
                try:
                    if method.upper() == "GET":
                        resp = await client.get(url, headers=req_headers)
                    else:
                        resp = await client.request(method.upper(), url, headers=req_headers, json=payload)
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
                        data = {}
                    if not isinstance(data, dict):
                        data = {"data": data}
                    if not data and not allow_empty:
                        last_err = f"{url} جواب خالی داد (HTTP {resp.status_code})."
                        continue
                    return True, resp.status_code, data, ""

                detail = _panel_error_text(resp)
                if resp.status_code in (404, 405):
                    last_err = f"پنل: {detail} (HTTP {resp.status_code}، {method.upper()} {path})"
                    continue
                last_err = f"پنل: {detail} (HTTP {resp.status_code})"
                break
    except Exception as exc:  # noqa: BLE001
        log.exception("Panel request crashed")
        return False, last_status, {}, f"خطای غیرمنتظره در اتصال به پنل: {exc}"

    return False, last_status, {}, last_err


async def test_panel_connection() -> tuple[bool, str]:
    ok, status, data, err = await _panel_request("GET", ["/api/v1/me"], timeout=15.0)
    if not ok:
        return False, err
    pool = data.get("pool")
    if isinstance(pool, dict):
        left_gb = _to_non_neg_int(pool.get("left_bytes"), 0) / (1024 ** 3)
        pool_txt = f"{left_gb:,.1f} گیگ از {pool.get('gb', '?')} گیگ"
        if pool.get("off"):
            pool_txt += " (پنل حجمی خاموش است)"
    else:
        pool_txt = "ندارد (پنل حجمی خریداری نشده)"
    counts = data.get("counts") if isinstance(data.get("counts"), dict) else {}
    return True, (
        f"اتصال به پنل برقرار است.\n"
        f"برند: {data.get('brand', '-')}\n"
        f"موجودی حجمی باقی‌مانده: {pool_txt}\n"
        f"تعداد کاربران: {counts.get('clients', '-')}"
    )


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


def _deep_find_wg_config(obj: Any, depth: int = 0) -> str:
    """کانفیگ متنی وایرگارد (شامل [Interface]) را داخل پاسخ پنل پیدا می‌کند"""
    if depth > 5 or obj is None:
        return ""
    if isinstance(obj, str):
        return obj.strip() if "[Interface]" in obj else ""
    if isinstance(obj, dict):
        for v in obj.values():
            found = _deep_find_wg_config(v, depth + 1)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _deep_find_wg_config(item, depth + 1)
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


def _panel_client_name(user_id: int, order_id: int) -> str:
    return f"u{user_id}_o{order_id}"[:32]


async def _fetch_panel_client(client_id: str) -> dict[str, Any]:
    ok, _, data, _ = await _panel_request("GET", [f"/api/v1/clients/{client_id}"], timeout=15.0)
    return data if ok else {}


async def provision_or_renew_panel_service(order: dict[str, Any]) -> tuple[bool, str, str, str]:
    """ساخت یا تمدید کاربر حجمی روی پنل nyxcraft (API v1).

    خروجی: (موفق؟، شناسه کاربر در پنل، لینک اشتراک، پیام)
    """
    order_id = _to_pos_int(order.get("id")) or 0
    user_id = _to_pos_int(order.get("user_id")) or 0
    days = _to_non_neg_int(order.get("days"), 0)
    gb = _to_gb_value(order.get("gb"), 1)
    mode = str(order.get("mode") or "new")
    target_uid = str(order.get("target_panel_uid") or "").strip()

    if gb <= 0:
        return False, "", "", "حجم سفارش نامعتبر است."

    # ---------------- تمدید ----------------
    if mode == "renew" and target_uid:
        if not target_uid.isdigit():
            return False, "", "", (
                f"شناسه سرویس ({target_uid}) شناسه واقعی پنل نیست؛ احتمالاً از تست‌های قبلی ثبت شده. "
                "برای این کاربر سرویس جدید بساز."
            )
        base = f"/api/v1/clients/{target_uid}"
        # ۱) شمارش مصرف از صفر  ۲) سقف حجم جدید  ۳) انقضا (۰ = بدون انقضا)
        steps: list[tuple[str, dict[str, Any] | None]] = [
            (f"{base}/reset", None),
            (f"{base}/volume", {"volume_gb": gb}),
            (f"{base}/expiry", {"days": days}),
        ]
        data: dict[str, Any] = {}
        for path, body in steps:
            ok_step, _, data_step, err_step = await _panel_request(
                "POST", [path], payload=body or {}, timeout=20.0, allow_empty=True
            )
            if not ok_step:
                log.error("Renew step failed for order=%s %s: %s", order_id, path, err_step)
                return False, "", "", f"تمدید ناموفق بود ({path.rsplit('/', 1)[-1]}): {err_step}"
            if data_step:
                data = data_step
        link = _deep_find_link({k: v for k, v in data.items() if k == "link"}) if data else ""
        if not link:
            link = _deep_find_link(await _fetch_panel_client(target_uid))
        return True, target_uid, link, "تمدید با موفقیت انجام شد"

    # ---------------- ساخت کاربر جدید ----------------
    svc_type = _order_svc(order)
    payload: dict[str, Any] = {
        "kind": "vol",
        "svc": svc_type,
        "name": _panel_client_name(user_id, order_id),
        "volume_gb": gb,
        "days": days,
        "devices": PANEL_DEVICES,
        "tags": ["telegram"],
    }
    payload.update(PANEL_EXTRA_PAYLOAD)
    # Idempotency-Key: اگر درخواست تکرار شود، پنل کاربر دوباره نمی‌سازد
    ok_post, _, data_post, err_detail = await _panel_request(
        "POST",
        ["/api/v1/clients"],
        payload=payload,
        timeout=30.0,
        headers={"Idempotency-Key": f"order-{order_id}"},
    )
    if not ok_post:
        return False, "", "", err_detail

    panel_id = data_post.get("id")
    if panel_id is None:
        log.error("Panel create returned no id for order=%s: %s", order_id, data_post)
        return False, "", "", f"پاسخ پنل شناسه کاربر نداشت: {str(data_post)[:300]}"
    uid = str(panel_id)
    link = str(data_post.get("link") or "").strip() or _deep_find_link(data_post)
    if not link and svc_type == "wg":
        link = _deep_find_wg_config(data_post)
    if not link:
        client_data = await _fetch_panel_client(uid)
        link = _deep_find_link(client_data) or (_deep_find_wg_config(client_data) if svc_type == "wg" else "")
    info = "سرویس ایجاد شد"
    if data_post.get("replayed"):
        info += " (درخواست تکراری بود؛ همان سرویس قبلی برگردانده شد)"
    if not link:
        info += " | بدون لینک"
    return True, uid, link, info


# ------------------------------------------------------------------
# تنظیمات داخلی، جدول‌های کمکی
# ------------------------------------------------------------------
def _init_feature_tables() -> None:
    with _DB_LOCK:
        conn = _connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS bot_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS free_tests (
                    user_id INTEGER PRIMARY KEY,
                    created_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS discount_codes (
                    code TEXT PRIMARY KEY,
                    percent INTEGER NOT NULL,
                    max_uses INTEGER NOT NULL DEFAULT 0,
                    used_count INTEGER NOT NULL DEFAULT 0,
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS discount_uses (
                    user_id INTEGER NOT NULL,
                    code TEXT NOT NULL,
                    order_id INTEGER,
                    PRIMARY KEY (user_id, code)
                );
                CREATE TABLE IF NOT EXISTS user_pending_code (
                    user_id INTEGER PRIMARY KEY,
                    code TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS notify_state (
                    service_id INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    PRIMARY KEY (service_id, kind)
                );
                """
            )
            conn.commit()
        finally:
            conn.close()


def get_setting(key: str, default: str = "") -> str:
    try:
        with _DB_LOCK:
            conn = _connect()
            try:
                row = conn.execute("SELECT value FROM bot_settings WHERE key = ?", (key,)).fetchone()
                return str(row["value"]) if row else default
            finally:
                conn.close()
    except sqlite3.Error:
        return default


def set_setting(key: str, value: str) -> None:
    with _DB_LOCK:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO bot_settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
            conn.commit()
        finally:
            conn.close()


def _notify_has(service_id: int, kind: str) -> bool:
    with _DB_LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT 1 FROM notify_state WHERE service_id = ? AND kind = ?", (service_id, kind)
            ).fetchone()
            return row is not None
        finally:
            conn.close()


def _notify_set(service_id: int, kind: str, on: bool) -> None:
    with _DB_LOCK:
        conn = _connect()
        try:
            if on:
                conn.execute(
                    "INSERT OR IGNORE INTO notify_state (service_id, kind) VALUES (?, ?)", (service_id, kind)
                )
            else:
                conn.execute("DELETE FROM notify_state WHERE service_id = ? AND kind = ?", (service_id, kind))
            conn.commit()
        finally:
            conn.close()


def _all_services() -> list[dict[str, Any]]:
    with _DB_LOCK:
        conn = _connect()
        try:
            rows = conn.execute("SELECT id, user_id, panel_uid, service_name FROM services").fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


# ------------------------------------------------------------------
# خواندن مصرف و انقضا از پنل
# ------------------------------------------------------------------
_VOL_KEYS = ("volume_gb", "total_gb", "data_limit_gb", "limit_gb", "volume", "total", "data_limit", "traffic_limit")
_USED_KEYS = ("used_gb", "usage_gb", "traffic_used_gb", "used", "usage", "used_traffic", "traffic_used")
_EXPIRY_KEYS = ("expiry", "expire", "expires_at", "expiry_at", "expire_at", "expiry_date", "expires")
_DAYS_LEFT_KEYS = ("days_left", "remaining_days", "expiry_days_left")


def _find_field(data: Any, keys: tuple[str, ...]) -> tuple[str, Any]:
    if not isinstance(data, dict):
        return "", None
    lowered = {str(k).lower(): v for k, v in data.items()}
    for key in keys:
        if key in lowered and lowered[key] not in (None, ""):
            return key, lowered[key]
    for val in data.values():
        if isinstance(val, dict):
            found_key, found_val = _find_field(val, keys)
            if found_key:
                return found_key, found_val
    return "", None


def _as_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _amount_to_gb(key: str, val: float) -> float:
    if key.endswith("_gb"):
        return val
    if val > 1e6:  # احتمالاً بر حسب بایت است
        return val / (1024 ** 3)
    return val


def parse_usage(data: dict[str, Any], now: float | None = None) -> dict[str, Any]:
    """مصرف، حجم و روزهای باقی‌مانده را از پاسخ پنل استخراج می‌کند (حدس‌زنی روی نام کلیدها)."""
    now = time.time() if now is None else now
    out: dict[str, Any] = {"total_gb": None, "used_gb": None, "percent": None, "days_left": None, "expired": False}

    vk, vv = _find_field(data, _VOL_KEYS)
    uk, uv = _find_field(data, _USED_KEYS)
    total = _as_float(vv)
    used = _as_float(uv)
    if total is not None and total > 0:
        total_gb = _amount_to_gb(vk, total)
        out["total_gb"] = round(total_gb, 2)
        if used is not None:
            used_gb = _amount_to_gb(uk, used)
            out["used_gb"] = round(used_gb, 2)
            out["percent"] = min(100.0, used_gb / total_gb * 100.0)

    dk, dv = _find_field(data, _DAYS_LEFT_KEYS)
    days_left = _as_float(dv)
    if days_left is not None and days_left <= 0:
        days_left = None  # صفر یعنی بدون انقضا
    if days_left is None:
        _, ev = _find_field(data, _EXPIRY_KEYS)
        ts = _as_float(ev)
        if ts is not None:
            if ts > 1e11:  # میلی‌ثانیه
                ts /= 1000.0
            if ts > 1e9:
                days_left = (ts - now) / 86400.0
        elif isinstance(ev, str) and ev.strip():
            try:
                dt = datetime.fromisoformat(ev.strip().replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                days_left = (dt.timestamp() - now) / 86400.0
            except ValueError:
                days_left = None
    if days_left is not None:
        out["days_left"] = round(days_left, 2)
        out["expired"] = days_left <= 0
    return out


_USAGE_CACHE: dict[str, tuple[float, dict[str, Any] | None]] = {}
USAGE_CACHE_TTL = 120.0


async def fetch_service_usage(panel_uid: str, fresh: bool = False) -> dict[str, Any] | None:
    key = str(panel_uid)
    if not key or not key.isdigit():
        return None
    cached = _USAGE_CACHE.get(key)
    if not fresh and cached and time.time() - cached[0] < USAGE_CACHE_TTL:
        return cached[1]
    try:
        data = await _fetch_panel_client(key)
    except Exception:  # noqa: BLE001
        log.exception("usage fetch failed for %s", key)
        return None
    usage: dict[str, Any] | None = None
    if data:
        parsed = parse_usage(data)
        if parsed["total_gb"] is not None or parsed["days_left"] is not None or parsed["expired"]:
            usage = parsed
    _USAGE_CACHE[key] = (time.time(), usage)
    return usage


def _usage_line(usage: dict[str, Any]) -> str:
    parts: list[str] = []
    if usage.get("used_gb") is not None and usage.get("total_gb") is not None:
        parts.append(f"📊 مصرف: {usage['used_gb']:.2f} از {usage['total_gb']:.2f} گیگ")
    elif usage.get("total_gb") is not None:
        parts.append(f"📦 حجم: {usage['total_gb']:.2f} گیگ")
    if usage.get("expired"):
        parts.append("⛔️ منقضی شده")
    elif usage.get("days_left") is not None:
        parts.append(f"⏳ {max(0, math.ceil(usage['days_left']))} روز مانده")
    return " | ".join(parts)


# ------------------------------------------------------------------
# هشدار مصرف ۸۰٪ و انقضا
# ------------------------------------------------------------------
def _alert_text(name: str, kind: str, usage: dict[str, Any]) -> str:
    safe_name = _esc(name)
    if kind == "usage":
        return (
            f"⚠️ <b>{safe_name}</b>\n"
            f"بیش از {USAGE_WARN_PERCENT}٪ از حجم سرویس‌تون مصرف شده "
            f"({usage['used_gb']:.2f} از {usage['total_gb']:.2f} گیگ).\n"
            "برای جلوگیری از قطع شدن، سرویس‌تون رو تمدید کنید 👇"
        )
    if kind == "soon":
        days = max(0, math.ceil(usage["days_left"] or 0))
        return (
            f"⏳ <b>{safe_name}</b>\n"
            f"حدود {days} روز دیگه اعتبار سرویس‌تون تموم می‌شه.\n"
            "برای ادامه‌ی اتصال، تمدید کنید 👇"
        )
    return (
        f"❌ <b>{safe_name}</b>\n"
        "سرویس شما منقضی شده است.\n"
        "برای دوباره فعال شدن، سرویس جدید بخرید یا تمدید کنید 👇"
    )


def _alert_markup(bot_username: str) -> InlineKeyboardMarkup | None:
    if not bot_username:
        return None
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🛒 خرید سرویس", url=f"https://t.me/{bot_username}?start=buy")],
        [InlineKeyboardButton("🔄 تمدید سرویس", url=f"https://t.me/{bot_username}?start=renew")],
    ])


async def _usage_check_once(bot: Any) -> int:
    username = str(getattr(bot, "username", "") or "")
    sent = 0
    for svc in _all_services():
        usage = await fetch_service_usage(str(svc["panel_uid"]), fresh=True)
        await asyncio.sleep(0.3)
        if usage is None:
            continue
        sid = int(svc["id"])

        usage_hit = usage["percent"] is not None and usage["percent"] >= USAGE_WARN_PERCENT
        if usage["expired"]:
            expiry_kind = "expired"
        elif usage["days_left"] is not None and usage["days_left"] <= EXPIRY_WARN_DAYS:
            expiry_kind = "soon"
        else:
            expiry_kind = ""

        # اگه وضعیت برگشته (مثلاً بعد از تمدید)، دفعه‌ی بعد دوباره هشدار داده می‌شه
        if not usage_hit:
            _notify_set(sid, "usage", False)
        for k in ("soon", "expired"):
            if k != expiry_kind:
                _notify_set(sid, k, False)

        to_send: list[str] = []
        if usage_hit and not _notify_has(sid, "usage"):
            to_send.append("usage")
        if expiry_kind and not _notify_has(sid, expiry_kind):
            to_send.append(expiry_kind)

        for kind in to_send:
            await _sticker_before(bot, int(svc["user_id"]))
            try:
                await bot.send_message(
                    chat_id=int(svc["user_id"]),
                    text=_alert_text(str(svc["service_name"]), kind, usage),
                    parse_mode=ParseMode.HTML,
                    reply_markup=_alert_markup(username),
                )
                sent += 1
            except TelegramError as exc:
                log.warning("alert %s to %s failed: %s", kind, svc["user_id"], exc)
            _notify_set(sid, kind, True)
    return sent


# ------------------------------------------------------------------
# پشتیبان‌گیری دیتابیس
# ------------------------------------------------------------------
def _make_db_snapshot() -> str:
    fd, path = tempfile.mkstemp(prefix="mahi_bot_", suffix=".db")
    os.close(fd)
    with _DB_LOCK:
        src = _connect()
        try:
            dst = sqlite3.connect(path)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
    return path


async def _backup_once(bot: Any) -> int:
    path = await asyncio.to_thread(_make_db_snapshot)
    try:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M")
        sent = 0
        for admin_id in ADMIN_IDS:
            try:
                with open(path, "rb") as fh:
                    await bot.send_document(
                        chat_id=admin_id,
                        document=fh,
                        filename=f"mahi_bot_{stamp}.db",
                        caption=f"🗂 پشتیبان دیتابیس ({stamp} UTC)",
                    )
                sent += 1
            except TelegramError as exc:
                log.warning("backup to admin %s failed: %s", admin_id, exc)
        return sent
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


async def backup_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.message
    if not user or not msg:
        return
    if not is_admin(user.id):
        await msg.reply_text("این دستور مخصوص مدیران ربات است.")
        return
    count = await _backup_once(context.bot)
    await msg.reply_text(f"✅ پشتیبان برای {count} مدیر ارسال شد.")


# ------------------------------------------------------------------
# حالت تعمیر و اعلان‌ها
# ------------------------------------------------------------------
MAINT_USER_TEXT = "🔧 ربات در حال به‌روزرسانی است و تا حدود {m} دقیقه دیگه در دسترس قرار می‌گیرد. لطفاً کمی صبر کنید 🙏"
MAINT_CHANNEL_TEXT = "🔧 ربات برای به‌روزرسانی موقتاً از دسترس خارج می‌شود.\nتا {m} دقیقه دیگه در دسترس قرار می‌گیرد 🙏\nممنون از صبر شما عزیزان 🌊"
MAINT_BACK_TEXT = "✅ به‌روزرسانی ربات تموم شد و دوباره در دسترس است. ممنون از صبوری‌تون 🙏"
MAINT_RESTART_TEXT = "🔧 ربات در حال به‌روزرسانی است و به‌زودی دوباره برمی‌گرده."


def maintenance_until() -> float:
    try:
        return float(get_setting("maintenance_until", "0") or 0)
    except ValueError:
        return 0.0


def maintenance_active() -> bool:
    return maintenance_until() > time.time()


async def _announce(bot: Any, text: str) -> bool:
    if not ANNOUNCE_CHAT:
        return False
    try:
        await _sticker_before(bot, ANNOUNCE_CHAT)
        await bot.send_message(chat_id=ANNOUNCE_CHAT, text=text)
        return True
    except (TelegramError, Exception) as exc:  # noqa: BLE001
        log.warning("announce failed: %s", exc)
        return False


def _ignore_non_private(update: Update) -> bool:
    """ربات فقط در چت خصوصی جواب می‌ده؛ گروه و کانال رو بی‌صدا نادیده می‌گیره."""
    chat = update.effective_chat
    return bool(chat and chat.type != "private")


async def maintenance_gate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """در حالت تعمیر، کاربرهای عادی پیام می‌گیرن؛ مدیرها همچنان کار می‌کنن."""
    if _ignore_non_private(update):
        raise ApplicationHandlerStop
    if not maintenance_active():
        return
    user = update.effective_user
    if not user or is_admin(user.id):
        return
    if update.callback_query:
        try:
            await update.callback_query.answer("ربات در حال به‌روزرسانی است.", show_alert=True)
        except TelegramError:
            pass
    remain = max(1, int((maintenance_until() - time.time() + 59) // 60))
    chat = update.effective_chat
    if chat:
        try:
            await _sticker_before(context.bot, chat.id)
            await context.bot.send_message(chat_id=chat.id, text=MAINT_USER_TEXT.format(m=remain))
        except TelegramError:
            pass
    raise ApplicationHandlerStop


async def maintenance_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.message
    if not user or not msg:
        return
    if not is_admin(user.id):
        await msg.reply_text("این دستور مخصوص مدیران ربات است.")
        return
    args = [a.translate(_DIGIT_MAP) for a in (context.args or [])]
    mode = args[0].lower() if args else ""

    if mode == "off":
        set_setting("maintenance_until", "0")
        ok = await _announce(context.bot, MAINT_BACK_TEXT)
        await msg.reply_text("حالت تعمیر خاموش شد." + (" اعلان برگشت در کانال ارسال شد." if ok else " (کانال اعلان تنظیم نشده یا ربات دسترسی پست ندارد)"))
        return

    if mode == "on":
        minutes = MAINTENANCE_DEFAULT_MIN
        if len(args) > 1 and args[1].isdigit():
            minutes = max(1, min(180, int(args[1])))
        set_setting("maintenance_until", str(time.time() + minutes * 60))
        ok = await _announce(context.bot, MAINT_CHANNEL_TEXT.format(m=minutes))
        await msg.reply_text(
            f"حالت تعمیر روشن شد ({minutes} دقیقه). "
            + ("اعلان در کانال ارسال شد." if ok else "اعلان کانال ارسال نشد (ANNOUNCE_CHAT را بررسی کنید).")
        )
        return

    await msg.reply_text(
        "نمونه استفاده:\n/maintenance on 5  (روشن برای ۵ دقیقه)\n/maintenance off  (خاموش)"
    )


BOT_DESCRIPTION = (
    "به Mahi Cloud خوش اومدی 🌊\n"
    "فیلترشکن و کانفیگ سریع و پایدار برای V2rayNG و V2Box.\n"
    "برای شروع دکمه‌ی Start رو بزن 🚀\n"
    "🎁 " + REF_HINT
)
BOT_SHORT_DESCRIPTION = "فیلترشکن و کانفیگ سریع و پایدار 🌊"


async def _apply_bot_profile(bot: Any) -> None:
    """توضیح ربات (صفحه‌ی اول قبل از Start) و منوی دستورات رو تنظیم می‌کنه."""
    try:
        await bot.set_my_description(description=BOT_DESCRIPTION[:512])
        await bot.set_my_short_description(short_description=BOT_SHORT_DESCRIPTION[:120])
        await bot.set_my_commands([
            BotCommand("start", "شروع"),
            BotCommand("help", "راهنما"),
            BotCommand("support", "پشتیبانی"),
        ])
    except TelegramError as exc:
        log.warning("bot profile not applied: %s", exc)


async def _post_init(app: Application) -> None:
    await _apply_bot_profile(app.bot)
    if get_setting("pending_return_notice") == "1":
        set_setting("pending_return_notice", "0")
        if AUTO_ANNOUNCE and not maintenance_active():
            await _announce(app.bot, MAINT_BACK_TEXT)
        set_setting("maintenance_until", "0")
    app.bot_data["bg_task"] = asyncio.create_task(_background_loop(app.bot))


async def _post_shutdown(app: Application) -> None:
    # اگه این ری‌استارت آپدیت باشه، بعد از بالا اومدن دوباره اعلان برگشت فرستاده می‌شه
    set_setting("pending_return_notice", "1" if AUTO_ANNOUNCE else "0")
    if AUTO_ANNOUNCE and not maintenance_active():
        try:
            await asyncio.wait_for(_announce(app.bot, MAINT_RESTART_TEXT), timeout=5)
        except Exception:  # noqa: BLE001
            pass
    task = app.bot_data.get("bg_task")
    if task:
        task.cancel()


async def _background_loop(bot: Any) -> None:
    await asyncio.sleep(30)
    while True:
        try:
            await _usage_check_once(bot)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("usage check failed")
        try:
            await _inactive_check_once(bot)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("inactive check failed")
        try:
            # پشتیبان فقط یک بار در بازه‌ی BACKUP_INTERVAL_SEC (پیش‌فرض ۲۴ ساعت)، نه با هر ری‌استارت
            last_ts = float(get_setting("last_backup_ts", "0") or 0)
            if time.time() - last_ts >= BACKUP_INTERVAL_SEC:
                await _backup_once(bot)
                set_setting("last_backup_ts", str(time.time()))
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("backup failed")
        await asyncio.sleep(CHECK_INTERVAL_SEC)


# ------------------------------------------------------------------
# استیکر متحرک قبل از پیام‌های ربات (مدیر یک استیکر می‌فرسته تا ذخیره بشه)
# ------------------------------------------------------------------
def _sticker_ids() -> list[str]:
    raw = get_setting("anim_stickers", "")
    try:
        ids = json.loads(raw) if raw else []
    except (ValueError, TypeError):
        ids = []
    return [str(x) for x in ids if x]


async def _sticker_before(bot: Any, chat_id: int) -> None:
    ids = _sticker_ids()
    if not ids or not chat_id:
        return
    fid = random.choice(ids)
    try:
        await bot.send_sticker(chat_id=chat_id, sticker=fid)
    except TelegramError as exc:
        log.warning("sticker to %s failed: %s", chat_id, exc)


async def sticker_capture(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.message
    if not user or not msg or not msg.sticker or not is_admin(user.id):
        return
    ids = _sticker_ids()
    if msg.sticker.file_id not in ids:
        ids.append(msg.sticker.file_id)
    set_setting("anim_stickers", json.dumps(ids[-30:]))
    if msg.sticker.is_animated or msg.sticker.is_video:
        note = "از این به بعد قبل از پیام‌های خودکار، یکی از استیکرها به‌صورت تصادفی ارسال می‌شود."
    else:
        note = "⚠️ این استیکر ساده (غیرمتحرک) است. برای متحرک، استیکر انیمیشنی بفرستید."
    await msg.reply_text(f"✅ استیکر ذخیره شد ({len(ids[-30:])} استیکر). {note}\nبرای حذف همه: /stickeroff")


async def stickeroff_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.message
    if not user or not msg or not is_admin(user.id):
        return
    set_setting("anim_stickers", "")
    await msg.reply_text("همه‌ی استیکرهای خودکار حذف شد.")


# ------------------------------------------------------------------
# یادآوری خرید به کاربرانی که چند روز خرید نکرده‌اند
# ------------------------------------------------------------------
INACTIVE_TEXT = (
    "👋 سلام {name}!\n"
    "چند روزه که سرویسی از ما نخریدی. اگه اتصال پایدار و سریع می‌خوای، "
    "همین الان از دکمه‌ی زیر سرویس تازه بخر 👇\n"
    "🎁 " + REF_HINT
)


async def _inactive_check_once(bot: Any) -> int:
    username = str(getattr(bot, "username", "") or "")
    cutoff = int(time.time()) - INACTIVE_DAYS * 86400
    with _DB_LOCK:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT u.user_id, u.name, u.created_at, "
                "(SELECT MAX(o.created_at) FROM orders o WHERE o.user_id = u.user_id AND o.status = 'completed') AS last_buy "
                "FROM users u"
            ).fetchall()
            rows = [dict(r) for r in rows]
        finally:
            conn.close()
    sent = 0
    for r in rows:
        last_ts = int(r["last_buy"] or r["created_at"] or 0)
        if last_ts <= 0 or last_ts > cutoff:
            continue
        key = f"inactive_sent:{r['user_id']}"
        if get_setting(key, "") == str(last_ts):
            continue  # برای این دوره‌ی بی‌خریدی قبلاً پیام داده شده
        await _sticker_before(bot, int(r["user_id"]))
        try:
            await bot.send_message(
                chat_id=int(r["user_id"]),
                text=INACTIVE_TEXT.format(name=_esc(r["name"] or "دوست عزیز")),
                parse_mode=ParseMode.HTML,
                reply_markup=_alert_markup(username),
            )
            sent += 1
        except TelegramError as exc:
            log.warning("inactive reminder to %s failed: %s", r["user_id"], exc)
        set_setting(key, str(last_ts))
        await asyncio.sleep(0.05)
    return sent


# ------------------------------------------------------------------
# پنل مدیریت با دکمه (فقط ادمین‌ها)
# ------------------------------------------------------------------
def _admin_panel_text() -> str:
    if maintenance_active():
        mins = max(1, int((maintenance_until() - time.time() + 59) // 60))
        maint = f"🔧 روشن (حدود {mins} دقیقه مونده)"
    else:
        maint = "✅ خاموش"
    sticker = "فعال" if _sticker_ids() else "غیرفعال"
    return (
        "⚙️ <b>پنل مدیریت</b>\n\n"
        f"حالت تعمیر: {maint}\n"
        f"استیکر خودکار: {sticker}\n"
        f"هشدار مصرف: {USAGE_WARN_PERCENT}٪ | هشدار انقضا: {EXPIRY_WARN_DAYS} روز\n"
        f"یادآوری خرید بعد از: {INACTIVE_DAYS} روز بی‌خریدی"
    )


def _admin_panel_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("💾 پشتیبان الان", callback_data="adm:backup")],
        [
            InlineKeyboardButton("🔧 تعمیر ۵ دقیقه", callback_data="adm:maint:5"),
            InlineKeyboardButton("🔧 تعمیر ۱۰ دقیقه", callback_data="adm:maint:10"),
        ],
        [InlineKeyboardButton("✅ خاموش کردن تعمیر", callback_data="adm:maint:0")],
        [InlineKeyboardButton("🔄 بروزرسانی وضعیت", callback_data="adm:refresh")],
    ])


async def show_admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.message
    if not user or not msg:
        return
    if not is_admin(user.id):
        await msg.reply_text("این بخش مخصوص مدیران ربات است.")
        return
    await msg.reply_text(_admin_panel_text(), parse_mode=ParseMode.HTML, reply_markup=_admin_panel_markup())


async def admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not q or not q.from_user:
        return
    if not is_admin(q.from_user.id):
        await q.message.reply_text("این بخش مخصوص مدیران ربات است.")
        return
    action = (q.data or "").split(":", 2)
    kind = action[1] if len(action) > 1 else ""
    arg = action[2] if len(action) > 2 else ""

    if kind == "backup":
        count = await _backup_once(context.bot)
        await q.message.reply_text(f"✅ پشتیبان برای {count} مدیر ارسال شد.")
        return
    if kind == "maint":
        minutes = int(arg or 0) if (arg or "0").isdigit() else 0
        if minutes <= 0:
            set_setting("maintenance_until", "0")
            ok = await _announce(context.bot, MAINT_BACK_TEXT)
            await q.message.reply_text("حالت تعمیر خاموش شد." + (" اعلان کانال ارسال شد." if ok else ""))
        else:
            minutes = min(180, minutes)
            set_setting("maintenance_until", str(time.time() + minutes * 60))
            ok = await _announce(context.bot, MAINT_CHANNEL_TEXT.format(m=minutes))
            await q.message.reply_text(
                f"حالت تعمیر روشن شد ({minutes} دقیقه)." + (" اعلان کانال ارسال شد." if ok else " اعلان کانال ارسال نشد.")
            )
    # بعد از هر کار، پنل رو تازه نشون بده
    try:
        await q.edit_message_text(_admin_panel_text(), parse_mode=ParseMode.HTML, reply_markup=_admin_panel_markup())
    except TelegramError:
        pass


# ------------------------------------------------------------------
# تست رایگان (هر کاربر یک بار)
# ------------------------------------------------------------------
def _claim_free_test(user_id: int) -> bool:
    with _DB_LOCK:
        conn = _connect()
        try:
            cur = conn.execute(
                "INSERT OR IGNORE INTO free_tests (user_id, created_at) VALUES (?, ?)",
                (user_id, int(time.time())),
            )
            conn.commit()
            return cur.rowcount == 1
        finally:
            conn.close()


def _release_free_test(user_id: int) -> None:
    with _DB_LOCK:
        conn = _connect()
        try:
            conn.execute("DELETE FROM free_tests WHERE user_id = ?", (user_id,))
            conn.commit()
        finally:
            conn.close()


def _volume_label(gb: float | int) -> str:
    if gb < 1:
        return f"{int(round(gb * 1000))} مگابایت"
    return f"{gb:g} گیگابایت"


_FREE_TEST_BUSY: set[int] = set()


async def show_free_sub_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    rows = [
        [InlineKeyboardButton("🆓 اکانت تست رایگان", callback_data="free:test")],
        [InlineKeyboardButton("🎲 پرتاب تاس", callback_data="free:dice")],
    ]
    if REF_ENABLED:
        rows.append([InlineKeyboardButton("👥 دعوت دوستان", callback_data="free:ref")])
    rows.append(_home_row())
    await update.message.reply_text(
        "🎁 <b>اشتراک رایگان</b>\n"
        f"{SEP}\n"
        "یکی از گزینه‌ها رو انتخاب کن 👇",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def free_test_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.message or (update.callback_query.message if update.callback_query else None)
    if not user or not msg:
        return
    # وقتی کاربر چند بار دکمه رو می‌زنه، فقط یک ساخت انجام می‌شه و بقیه منتظر می‌مونن
    if user.id in _FREE_TEST_BUSY:
        await msg.reply_text("⏳ تست رایگانت در حال ساخته شدنه.\nچند ثانیه دیگه صبر کن.")
        return
    if not _claim_free_test(user.id):
        await msg.reply_text("🆓 تست رایگان قبلاً برای تو استفاده شده.\nبرای خرید سرویس، از «🛒 خرید سرویس» استفاده کن.")
        return
    _FREE_TEST_BUSY.add(user.id)
    try:
        await _create_free_test(msg, user)
    finally:
        _FREE_TEST_BUSY.discard(user.id)


async def _create_free_test(msg: Any, user: Any) -> None:

    order = {
        "id": int(time.time()),
        "user_id": user.id,
        "gb": FREE_TEST_GB,
        "days": FREE_TEST_DAYS,
        "mode": "new",
        "svc": "vpn",
        "plan_name": "تست رایگان",
        "target_panel_uid": "",
    }
    ok, panel_uid, link, info = await provision_or_renew_panel_service(order)
    gb_used = FREE_TEST_GB
    if not ok and FREE_TEST_GB < 1:
        # اگه پنل حجم اعشاری رو نپذیرفت، به ۱ گیگ برمی‌گردیم
        log.warning("free test %s GB refused by panel (%s); retrying with 1 GB", FREE_TEST_GB, info)
        order["gb"] = 1
        ok, panel_uid, link, info = await provision_or_renew_panel_service(order)
        gb_used = 1
    if not ok:
        _release_free_test(user.id)
        log.error("free test failed for %s: %s", user.id, info)
        await msg.reply_text("❌ ساخت تست رایگان انجام نشد.\nکمی بعد دوباره امتحان کن یا با پشتیبانی در تماس باش.")
        return

    service_name = f"تست رایگان ({_volume_label(gb_used)} | {_format_time_limit(FREE_TEST_DAYS)})"
    with _DB_LOCK:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO services (user_id, panel_uid, service_name, config_link, created_at) VALUES (?, ?, ?, ?, ?)",
                (user.id, panel_uid, service_name, link or "", int(time.time())),
            )
            conn.commit()
        finally:
            conn.close()

    lines = [
        "🆓 <b>تست رایگانت فعال شد!</b>",
        f"💾 حجم: {_volume_label(gb_used)}",
        f"🕒 زمان: {_format_time_limit(FREE_TEST_DAYS)}",
    ]
    if link:
        lines.append(f"🔗 لینک اشتراک / کانفیگ:\n<code>{_esc(link)}</code>")
    lines.append("🛒 برای خرید حجم بیشتر، از «خرید سرویس» استفاده کن.")
    await msg.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


# ---------------------------- بازی تاس ----------------------------
_DICE_BUSY: set[int] = set()


def _ensure_dice_table() -> None:
    with _DB_LOCK:
        conn = _connect()
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS dice_plays (user_id INTEGER PRIMARY KEY, last_at INTEGER NOT NULL, won INTEGER NOT NULL DEFAULT 0)"
            )
            conn.commit()
        finally:
            conn.close()


def _dice_last_play(user_id: int) -> int:
    _ensure_dice_table()
    with _DB_LOCK:
        conn = _connect()
        try:
            row = conn.execute("SELECT last_at FROM dice_plays WHERE user_id = ?", (user_id,)).fetchone()
            return int(row["last_at"]) if row else 0
        finally:
            conn.close()


def _dice_set_play(user_id: int, won: bool) -> None:
    _ensure_dice_table()
    with _DB_LOCK:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO dice_plays (user_id, last_at, won) VALUES (?, ?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET last_at = excluded.last_at, won = excluded.won",
                (user_id, int(time.time()), 1 if won else 0),
            )
            conn.commit()
        finally:
            conn.close()


async def dice_game(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    q = update.callback_query
    msg = q.message if q else update.message
    if not user or not msg:
        return
    if user.id in _DICE_BUSY:
        await msg.reply_text("🎲 تاس قبلی هنوز داره می‌چرخه، چند ثانیه صبر کن.")
        return
    now = int(time.time())
    wait = _dice_last_play(user.id) + DICE_COOLDOWN_DAYS * 86400 - now
    if wait > 0:
        if wait >= 86400:
            left = f"{-(-wait // 86400)} روز دیگه"
        else:
            left = f"{-(-wait // 3600)} ساعت دیگه"
        await msg.reply_text(
            f"🎲 هر {DICE_COOLDOWN_DAYS} روز یک بار می‌تونی تاس بندازی.\nتاس بعدی شما: {left}."
        )
        return

    _DICE_BUSY.add(user.id)
    try:
        sent = await msg.reply_dice(emoji="🎲")
        value = int(sent.dice.value) if sent and sent.dice else 0
        await asyncio.sleep(3)
        if value != DICE_WIN_VALUE:
            _dice_set_play(user.id, won=False)
            await msg.reply_text(
                f"🎲 عدد {value} اومد؛ این بار شش نیومد!\n"
                f"{DICE_COOLDOWN_DAYS} روز دیگه دوباره شانستون رو امتحان کنید. "
                "تا اون موقع با دعوت دوستان هم می‌تونید سرویس رایگان بگیرید."
            )
            return

        order = {
            "id": int(time.time()),
            "user_id": user.id,
            "gb": DICE_GB,
            "days": DICE_DAYS,
            "mode": "new",
            "svc": "vpn",
            "plan_name": "جایزه‌ی تاس",
            "target_panel_uid": "",
        }
        ok, panel_uid, link, info = await provision_or_renew_panel_service(order)
        if not ok:
            log.error("dice prize failed for %s: %s", user.id, info)
            await msg.reply_text("❌ ساخت جایزه انجام نشد.\nکمی بعد دوباره امتحان کن یا با پشتیبانی در تماس باش.")
            return
        _dice_set_play(user.id, won=True)
        service_name = f"جایزه‌ی تاس ({_volume_label(DICE_GB)} | {_format_time_limit(DICE_DAYS)})"
        with _DB_LOCK:
            conn = _connect()
            try:
                conn.execute(
                    "INSERT INTO services (user_id, panel_uid, service_name, config_link, created_at) VALUES (?, ?, ?, ?, ?)",
                    (user.id, panel_uid, service_name, link or "", int(time.time())),
                )
                conn.commit()
            finally:
                conn.close()
        lines = [
            "🎉 <b>شش اومد! جایزه‌ت فعال شد</b>",
            f"💾 حجم: {_volume_label(DICE_GB)}",
            f"🕒 زمان: {_format_time_limit(DICE_DAYS)}",
        ]
        if link:
            lines.append(f"🔗 لینک اشتراک / کانفیگ:\n<code>{_esc(link)}</code>")
        await msg.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)
    finally:
        _DICE_BUSY.discard(user.id)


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
        "✅ <b>سرویس شما فعال شد!</b>",
        f"📦 پلن: {_esc(plan_name)}",
        f"💾 حجم: {gb_val:,} گیگ",
        f"🕒 زمان: {_format_time_limit(days_val)}",
        f"👥 محدودیت کاربر: {_format_user_limit()}",
    ]
    if panel_uid:
        msg_lines.append(f"🆔 شناسه سرویس: <code>{_esc(panel_uid)}</code>")
    if link:
        msg_lines.append(f"🔗 لینک اشتراک / کانفیگ:\n<code>{_esc(link)}</code>")
    else:
        msg_lines.append("ℹ️ لینک سرویس ثبت شد. اگه لینک رو پیدا نکردی، با پشتیبانی هماهنگ کن.")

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


# ------------------------------------------------------------------
# قفل عضویت در کانال
# ------------------------------------------------------------------
_MEMBER_STATUSES = {"creator", "administrator", "member"}
JOIN_PROMPT_TEXT = (
    "🔒 برای استفاده از ربات، اول باید عضو کانال ما بشی.\n"
    "بعد از عضویت، دکمه‌ی «✅ عضو شدم» رو بزن."
)
NOT_YET_MEMBER_TEXT = (
    "⚠️ هنوز عضو کانال نشدی.\nاول عضو شو و بعد دوباره «✅ عضو شدم» رو بزن."
)


def _channel_join_url() -> str:
    if REQUIRED_CHANNEL_LINK:
        return REQUIRED_CHANNEL_LINK
    if REQUIRED_CHANNEL.startswith("@"):
        return f"https://t.me/{REQUIRED_CHANNEL[1:]}"
    return ""


def _join_prompt_markup() -> InlineKeyboardMarkup:
    rows = []
    url = _channel_join_url()
    if url:
        rows.append([InlineKeyboardButton("📢 عضویت در کانال", url=url)])
    rows.append([InlineKeyboardButton("✅ عضو شدم", callback_data=CHECK_JOIN_CALLBACK)])
    return InlineKeyboardMarkup(rows)


async def is_channel_member(bot: Any, user_id: int) -> bool:
    if not REQUIRED_CHANNEL or is_admin(user_id):
        return True
    try:
        member = await bot.get_chat_member(chat_id=REQUIRED_CHANNEL, user_id=user_id)
    except TelegramError as exc:
        # اگر ربات ادمین کانال نباشد یا کانال اشتباه باشد، کاربران قفل می‌مانند و خطا در لاگ ثبت می‌شود
        log.error("Channel membership check failed (channel=%s, user=%s): %s", REQUIRED_CHANNEL, user_id, exc)
        return False
    if member.status == "restricted":
        return bool(getattr(member, "is_member", False))
    return member.status in _MEMBER_STATUSES


async def channel_gate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """اولین هندلر (گروه -1): کاربرانی که عضو کانال نیستند را متوقف می‌کند."""
    if _ignore_non_private(update):
        raise ApplicationHandlerStop
    if not REQUIRED_CHANNEL:
        user0 = update.effective_user
        if user0:
            await _maybe_credit_referral(update, context, user0.id)
        return
    if update.callback_query and update.callback_query.data == CHECK_JOIN_CALLBACK:
        return  # دکمه «عضو شدم» خودش بررسی می‌کند
    user = update.effective_user
    if not user:
        return
    if await is_channel_member(context.bot, user.id):
        await _maybe_credit_referral(update, context, user.id)
        return

    _reset_user_flow(context)
    if update.message and not user_exists(user.id):
        ref = _ref_from_start_text(update.message.text or "")
        if ref and ref != user.id:
            save_ref_pending(user.id, ref)
    if update.callback_query:
        try:
            await update.callback_query.answer("ابتدا در کانال عضو شوید.", show_alert=True)
        except TelegramError:
            pass
    chat = update.effective_chat
    if chat:
        try:
            await context.bot.send_message(
                chat_id=chat.id,
                text=JOIN_PROMPT_TEXT,
                reply_markup=_join_prompt_markup(),
            )
        except TelegramError as exc:
            log.warning("Could not send join prompt to %s: %s", user.id, exc)
    raise ApplicationHandlerStop


def _gift_visible(user_id: int) -> bool:
    return GIFT_CARD_PUBLIC or is_admin(user_id)


def main_reply_keyboard(update: Any = None) -> ReplyKeyboardMarkup:
    user = getattr(update, "effective_user", None) if update is not None else None
    user_id = int(user.id) if user else 0
    rows = [
        [KeyboardButton("🛒 خرید سرویس"), KeyboardButton("🔄 تمدید سرویس")],
        [KeyboardButton("📱 سرویس‌های من"), KeyboardButton("💰 کیف پول و شارژ")],
        [KeyboardButton(FREE_SUB_BUTTON)],
        [KeyboardButton(ACCOUNT_BUTTON), KeyboardButton("☎️ پشتیبانی")],
    ]
    if is_admin(user_id):
        rows.append([KeyboardButton(ADMIN_PANEL_BUTTON)])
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


def render_custom_gb_invoice(digits: str, mode: str = "new", target_uid: str = "", svc: str = "vpn") -> str:
    gb_num = _to_pos_int(digits)
    if gb_num is not None:
        gb_display = f"{gb_num:,} گیگ"
        selected_display = f"{gb_num:,} گیگ"
        amount = gb_num * price_per_gb(svc)
        amount_display = f"{amount:,} تومان"
    else:
        gb_display = "–"
        selected_display = "–"
        amount_display = "0 تومان"

    header_extra = ""
    if mode == "renew" and target_uid:
        header_extra = f"\n🔄 تمدید سرویس: <code>{_esc(target_uid)}</code>"

    svc_label = "🔐 وایرگارد" if svc == "wg" else "🛡 VPN"
    return (
        f"💼 <b>فاکتور خرید</b>{header_extra}\n"
        f"{SEP}\n"
        f"🔌 نوع سرویس: <b>{svc_label}</b>\n"
        f"💾 حجم: <b>{gb_display}</b>\n"
        "🕒 زمان: <b>نامحدود</b>\n"
        "👥 کاربر: <b>نامحدود</b>\n"
        f"{SEP}\n"
        f"💵 مبلغ: <b>{amount_display}</b>\n"
        f"💲 قیمت هر گیگ: <b>{price_per_gb(svc):,} تومان</b>\n"
        f"{SEP}\n"
        "👇 حجم موردنظرت رو با دکمه‌های زیر وارد کن."
    )


# ---------------------------- سطح و تخفیف ----------------------------
def user_total_spent(user_id: int) -> int:
    with _DB_LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT COALESCE(SUM(amount), 0) AS total FROM orders WHERE user_id = ? AND status = 'completed'",
                (user_id,),
            ).fetchone()
            return int(row["total"] or 0)
        finally:
            conn.close()


def user_tier_info(user_id: int) -> dict[str, Any]:
    total = user_total_spent(user_id)
    current: tuple[str, int, int] | None = None
    nxt: tuple[str, int, int] | None = None
    for t in DISCOUNT_TIERS:
        if total >= t[1]:
            current = t
        elif nxt is None:
            nxt = t
    return {
        "total": total,
        "name": current[0] if current else "",
        "pct": current[2] if current else 0,
        "next_name": nxt[0] if nxt else "",
        "next_at": nxt[1] if nxt else 0,
        "next_pct": nxt[2] if nxt else 0,
    }


def _normalize_code(raw: str) -> str:
    return (raw or "").translate(_DIGIT_MAP).strip().upper().replace(" ", "")


def get_discount_code(code: str) -> dict[str, Any] | None:
    with _DB_LOCK:
        conn = _connect()
        try:
            return _row(conn.execute("SELECT * FROM discount_codes WHERE code = ?", (code,)).fetchone())
        finally:
            conn.close()


def code_problem(user_id: int, code: str) -> str:
    # رشته‌ی خالی یعنی کد برای این کاربر همین الان قابل استفاده است
    info = get_discount_code(code)
    if not info or not int(info.get("active") or 0):
        return "❌ کد تخفیف معتبر نیست."
    max_uses = int(info.get("max_uses") or 0)
    if max_uses and int(info.get("used_count") or 0) >= max_uses:
        return "❌ ظرفیت استفاده از این کد تمام شده است."
    with _DB_LOCK:
        conn = _connect()
        try:
            used = conn.execute(
                "SELECT 1 FROM discount_uses WHERE user_id = ? AND code = ?", (user_id, code)
            ).fetchone()
        finally:
            conn.close()
    if used:
        return "❌ شما قبلاً از این کد استفاده کرده‌اید."
    return ""


def get_pending_code(user_id: int) -> str:
    with _DB_LOCK:
        conn = _connect()
        try:
            row = conn.execute("SELECT code FROM user_pending_code WHERE user_id = ?", (user_id,)).fetchone()
            return str(row["code"]) if row else ""
        finally:
            conn.close()


def set_pending_code(user_id: int, code: str) -> None:
    with _DB_LOCK:
        conn = _connect()
        try:
            conn.execute("INSERT OR REPLACE INTO user_pending_code (user_id, code) VALUES (?, ?)", (user_id, code))
            conn.commit()
        finally:
            conn.close()


def clear_pending_code(user_id: int) -> None:
    with _DB_LOCK:
        conn = _connect()
        try:
            conn.execute("DELETE FROM user_pending_code WHERE user_id = ?", (user_id,))
            conn.commit()
        finally:
            conn.close()


def consume_discount_code(user_id: int, code: str, order_id: int) -> None:
    with _DB_LOCK:
        conn = _connect()
        try:
            conn.execute(
                "INSERT OR IGNORE INTO discount_uses (user_id, code, order_id) VALUES (?, ?, ?)",
                (user_id, code, order_id),
            )
            conn.execute("UPDATE discount_codes SET used_count = used_count + 1 WHERE code = ?", (code,))
            conn.execute("DELETE FROM user_pending_code WHERE user_id = ?", (user_id,))
            conn.commit()
        finally:
            conn.close()


def price_with_discount(user_id: int, base: int) -> dict[str, Any]:
    # بین تخفیف سطح و کد تخفیف، هر کدام درصدش بیشتر باشه اعمال میشه (تخفیف‌ها جمع نمی‌شن)
    tier = user_tier_info(user_id)
    tier_pct = int(tier["pct"])
    code = get_pending_code(user_id)
    dropped = ""
    code_pct = 0
    if code:
        problem = code_problem(user_id, code)
        if problem:
            clear_pending_code(user_id)
            dropped = f"کد تخفیف {code} دیگر معتبر نیست و حذف شد."
            code = ""
        else:
            row = get_discount_code(code)
            code_pct = int(row["percent"]) if row else 0
    use_code = bool(code) and code_pct > tier_pct
    if code and not use_code and not dropped:
        dropped = f"کد تخفیف شما از تخفیف سطح {tier['name']} کمتر است، پس تخفیف سطح اعمال شد."
    pct = code_pct if use_code else tier_pct
    final = base - (base * pct) // 100
    if use_code:
        source = "code"
    elif tier_pct:
        source = "tier"
    else:
        source = ""
    return {
        "base": base,
        "final": final,
        "pct": pct,
        "source": source,
        "tier_name": tier["name"],
        "code": code if use_code else "",
        "dropped": dropped,
    }


async def show_tier_info(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not update.message:
        return
    info = user_tier_info(user.id)
    lines = ["🏅 <b>سطح و تخفیف شما</b>", ""]
    lines.append(f"💰 مجموع خریدهای موفق: <b>{info['total']:,} تومان</b>")
    if info["name"]:
        lines.append(f"🏅 سطح فعلی: <b>{_esc(info['name'])}</b> (تخفیف {info['pct']}٪ روی هر سفارش)")
    else:
        lines.append("🏅 سطح فعلی: هنوز سطحی ندارید")
    if info["next_name"]:
        remain = max(0, info["next_at"] - info["total"])
        lines.append(
            f"⬆️ سطح بعدی: <b>{_esc(info['next_name'])}</b> ({info['next_pct']}٪)، "
            f"{remain:,} تومان دیگه خرید کنید."
        )
    else:
        lines.append("🎉 شما بالاترین سطح را دارید.")
    lines.append("")
    lines.append("<b>سطح‌ها:</b>")
    for name, threshold, pct in DISCOUNT_TIERS:
        lines.append(f"• {_esc(name)}: از {threshold:,} تومان خرید به بالا، {pct}٪ تخفیف")
    await update.message.reply_text(
        "\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=main_reply_keyboard(update)
    )


# ---------------------------- کوییز انتخاب پلن ----------------------------
QUIZ_USAGE: dict[str, tuple[str, int]] = {
    "l": ("🌐 پیام‌رسان و مرور سبک", 10),
    "v": ("📺 یوتیوب و تماشای ویدیو", 40),
    "h": ("🎮 بازی و دانلود سنگین", 120),
}
QUIZ_DEVICES: dict[str, tuple[str, float]] = {
    "1": ("📱 ۱ دستگاه", 1.0),
    "2": ("💻 ۲ تا ۳ دستگاه", 1.5),
    "4": ("🖥 ۴ دستگاه یا بیشتر", 2.0),
}


def _pick_plan_for_gb(target_gb: float) -> dict[str, Any] | None:
    plans = list_active_plans()
    if not plans:
        return None
    fit = [p for p in plans if _to_non_neg_int(p.get("gb"), 0) >= target_gb]
    if fit:
        return min(fit, key=lambda p: (_to_non_neg_int(p.get("gb"), 0), _to_non_neg_int(p.get("price"), 0)))
    return max(plans, key=lambda p: _to_non_neg_int(p.get("gb"), 0))


async def quiz_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, data: str) -> None:
    q = update.callback_query
    parts = data.split(":")
    if len(parts) >= 2 and parts[1] == "start":
        rows = [[InlineKeyboardButton(label, callback_data=f"quiz:u:{key}")] for key, (label, _) in QUIZ_USAGE.items()]
        rows.append(_home_row())
        await q.message.reply_text(
            "🤔 <b>کدوم پلن برای من مناسبه؟</b>\n"
            f"{SEP}\n"
            "<b>مرحله ۱ از ۲</b>\n"
            "بیشتر از اینترنت برای چی استفاده می‌کنی؟ 👇",
            reply_markup=InlineKeyboardMarkup(rows),
            parse_mode=ParseMode.HTML,
        )
        return
    if len(parts) == 3 and parts[1] == "u" and parts[2] in QUIZ_USAGE:
        rows = [
            [InlineKeyboardButton(label, callback_data=f"quiz:r:{parts[2]}:{key}")]
            for key, (label, _) in QUIZ_DEVICES.items()
        ]
        rows.append([InlineKeyboardButton("◀️ مرحله‌ی قبل", callback_data="quiz:start")])
        rows.append(_home_row())
        await q.message.reply_text(
            "🤔 <b>کدوم پلن برای من مناسبه؟</b>\n"
            f"{SEP}\n"
            "<b>مرحله ۲ از ۲</b>\n"
            "چند دستگاه قراره وصل بشه؟ 👇",
            reply_markup=InlineKeyboardMarkup(rows),
            parse_mode=ParseMode.HTML,
        )
        return
    if len(parts) == 4 and parts[1] == "r" and parts[2] in QUIZ_USAGE and parts[3] in QUIZ_DEVICES:
        target = QUIZ_USAGE[parts[2]][1] * QUIZ_DEVICES[parts[3]][1]
        plan = _pick_plan_for_gb(target)
        if not plan:
            await q.message.reply_text("فعلاً پلنی برای پیشنهاد نداریم. از «🛒 خرید سرویس» استفاده کنید.")
            return
        plan_id = _to_non_neg_int(plan.get("id"), 0)
        text = (
            "🎯 <b>پیشنهاد ما برای تو</b>\n"
            f"{SEP}\n"
            f"📦 پلن: <b>{_esc(plan['name'])}</b>\n"
            f"💾 حجم: <b>{_to_non_neg_int(plan.get('gb'), 0):,} گیگ</b>\n"
            f"💰 قیمت: <b>{_to_non_neg_int(plan.get('price'), 0):,} تومان</b>\n"
            f"{SEP}\n"
            f"📊 حجم تقریبی مورد نیازت: حدود {int(target):,} گیگ"
        )
        rows = [
            [InlineKeyboardButton("🛒 خرید همین پلن", callback_data=f"buy:{plan_id}")],
            [InlineKeyboardButton("🔁 دوباره بسنجم", callback_data="quiz:start")],
            [InlineKeyboardButton("◀️ همه‌ی دسته‌ها", callback_data="cat:back")],
            _home_row(),
        ]
        await q.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(rows))
        return


# ---------------------------- مدیریت کد تخفیف (ادمین) ----------------------------
async def emoji_id_capture(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # فقط ادمین: ایموجی سفارشی بفرسته، شناسه‌ها رو جواب می‌ده
    msg = update.message
    user = update.effective_user
    if not msg or not user or not is_admin(user.id):
        return
    ents = [e for e in (msg.entities or []) if e.type == "custom_emoji"]
    if not ents:
        return
    lines = ["🆔 <b>شناسه‌ی ایموجی‌های سفارشی</b>"]
    for e in ents:
        char = (msg.text or "")[e.offset:e.offset + e.length]
        lines.append(f"{_esc(char)} → <code>{_esc(str(e.custom_emoji_id))}</code>")
    await msg.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def emojiid_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user or not is_admin(update.effective_user.id):
        return
    await update.message.reply_text(
        "ایموجی سفارشی رو همین‌جا بفرست تا شناسه‌اش رو بگیری.\n"
        "بعد شناسه‌ها رو در BUTTON_ICONS به‌صورت JSON بذار، مثل:\n"
        '<code>{"cat:lite": "شناسه"}</code>',
        parse_mode=ParseMode.HTML,
    )


async def plancat_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.message
    if not user or not msg or not is_admin(user.id):
        return
    parts = (msg.text or "").split()[1:]
    usage = "استفاده:\n/plancat list\n/plancat ID limitless|premium|lite"
    if not parts:
        await msg.reply_text(usage)
        return
    if parts[0].lower() == "list":
        with _DB_LOCK:
            conn = _connect()
            try:
                rows = conn.execute("SELECT id, name, gb, price, category, active FROM plans ORDER BY category, price").fetchall()
            finally:
                conn.close()
        if not rows:
            await msg.reply_text("هیچ پلنی ثبت نشده.")
            return
        lines = [f"{r['id']} | {_esc(r['name'])} | {r['gb']} گیگ | {r['price']:,} | {r['category']} | {'فعال' if r['active'] else 'غیرفعال'}" for r in rows]
        await msg.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)
        return
    if len(parts) >= 2:
        plan_id = _to_pos_int(parts[0].translate(_DIGIT_MAP))
        cat = parts[1].lower()
        if plan_id and cat in PLAN_CATEGORY_KEYS:
            with _DB_LOCK:
                conn = _connect()
                try:
                    cur = conn.execute("UPDATE plans SET category = ? WHERE id = ?", (cat, plan_id))
                    conn.commit()
                    changed = cur.rowcount
                finally:
                    conn.close()
            await msg.reply_text("✅ دسته‌ی پلن ثبت شد." if changed else "پلنی با این شناسه پیدا نشد.")
            return
    await msg.reply_text(usage)


async def discount_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.message
    if not user or not msg or not is_admin(user.id):
        return
    parts = (msg.text or "").split()[1:]
    usage = (
        "استفاده:\n"
        "/discount add CODE PERCENT [MAX_USES]\n"
        "/discount off CODE\n"
        "/discount list"
    )
    if not parts:
        await msg.reply_text(usage)
        return
    action = parts[0].lower()
    if action == "add" and len(parts) >= 3:
        code = _normalize_code(parts[1])
        pct = _to_pos_int(parts[2].translate(_DIGIT_MAP))
        max_uses = _to_non_neg_int(parts[3].translate(_DIGIT_MAP), 0) if len(parts) >= 4 else 0
        if not code or not pct or pct > 90:
            await msg.reply_text("کد و درصد معتبر وارد کنید (درصد بین ۱ و ۹۰).")
            return
        with _DB_LOCK:
            conn = _connect()
            try:
                conn.execute(
                    "INSERT INTO discount_codes (code, percent, max_uses, used_count, active, created_at) "
                    "VALUES (?, ?, ?, 0, 1, ?) "
                    "ON CONFLICT(code) DO UPDATE SET percent = excluded.percent, "
                    "max_uses = excluded.max_uses, active = 1",
                    (code, pct, max_uses, int(time.time())),
                )
                conn.commit()
            finally:
                conn.close()
        await msg.reply_text(f"✅ کد {code} با {pct}٪ تخفیف فعال شد. سقف استفاده: {max_uses or 'نامحدود'}")
        return
    if action == "off" and len(parts) >= 2:
        code = _normalize_code(parts[1])
        with _DB_LOCK:
            conn = _connect()
            try:
                cur = conn.execute("UPDATE discount_codes SET active = 0 WHERE code = ?", (code,))
                conn.commit()
                changed = cur.rowcount
            finally:
                conn.close()
        await msg.reply_text("✅ کد غیرفعال شد." if changed else "کدی با این نام پیدا نشد.")
        return
    if action == "list":
        with _DB_LOCK:
            conn = _connect()
            try:
                rows = conn.execute("SELECT * FROM discount_codes ORDER BY created_at DESC LIMIT 30").fetchall()
            finally:
                conn.close()
        if not rows:
            await msg.reply_text("هیچ کد تخفیفی ثبت نشده.")
            return
        lines = [
            f"{_esc(r['code'])}: {r['percent']}٪ | استفاده {r['used_count']}/{r['max_uses'] or '∞'} | "
            f"{'فعال' if r['active'] else 'غیرفعال'}"
            for r in rows
        ]
        await msg.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)
        return
    await msg.reply_text(usage)


# ---------------------------- حساب کاربری و آموزش ----------------------------
async def show_account(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not update.message:
        return
    tier = user_tier_info(user.id)
    services = list_user_services(user.id)
    lines = [
        "👤 <b>حساب کاربری</b>",
        "",
        SEP,
        f"🆔 شناسه‌ی شما: <code>{user.id}</code>",
        f"💰 موجودی کیف پول: <b>{get_wallet_balance(user.id):,} تومان</b>",
        f"📱 تعداد سرویس‌های فعال: <b>{len(services)}</b>",
        f"🛍 مجموع خریدهای موفق: <b>{tier['total']:,} تومان</b>",
        SEP,
    ]
    if tier["name"]:
        lines.append(f"🏅 سطح: <b>{_esc(tier['name'])}</b> ({tier['pct']}٪ تخفیف)")
    else:
        lines.append("🏅 سطح: هنوز سطحی ندارید")
    rows = [[InlineKeyboardButton("🏷 کد تخفیف دارم", callback_data="acc:discount")]]
    second = [InlineKeyboardButton("📖 راهنما", callback_data="acc:help")]
    if _gift_visible(user.id):
        second.append(InlineKeyboardButton("🎁 کارت هدیه", callback_data="acc:gift"))
    rows.append(second)
    if REF_ENABLED:
        rows.append([InlineKeyboardButton("👥 دعوت دوستان", callback_data="acc:ref")])
    markup = InlineKeyboardMarkup(rows)
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=markup)


async def show_tutorial_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message or (update.callback_query.message if update.callback_query else None)
    if not msg:
        return
    rows: list[list[InlineKeyboardButton]] = []
    for label, url in APP_LINKS:
        rows.append([InlineKeyboardButton(f"⬇️ {label}", url=url)])
    if TUTORIAL_URL.startswith("https://"):
        rows.append([InlineKeyboardButton("📖 آموزش اتصال", url=TUTORIAL_URL)])
    if not rows:
        await msg.reply_text(
            "📚 فعلاً لینک آموزش و اپلیکیشن‌ها تنظیم نشده. برای راهنمایی با پشتیبانی در تماس باشید.",
            reply_markup=main_reply_keyboard(update),
        )
        return
    await msg.reply_text(
        "📚 <b>آموزش و دانلود اپلیکیشن</b>\n\nاپلیکیشن مورد نظرت رو از دکمه‌های زیر دانلود کن:",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(rows),
    )


# ---------------------------- دسته‌های پلن ----------------------------
# ترتیب نمایش: Limitless ← Premium ← Lite. توضیح‌ها رو می‌تونی همین‌جا عوض کنی.
PLAN_CATEGORIES: list[tuple[str, str, str]] = [
    ("limitless", "♾ Limitless", "پلن‌های حجم بالا برای کاربرهایی که حجم زیاد لازم دارن."),
    ("premium", "💎 Premium", "پلن‌های حرفه‌ای با امکانات بیشتر و کیفیت بالاتر."),
    ("lite", "⚡ Lite", "پلن اقتصادی برای استفاده‌ی روزمره."),
]
PLAN_CATEGORY_KEYS = {k for k, _, _ in PLAN_CATEGORIES}
# ویژگی‌های هر دسته (هر خط یک تیک). متن‌ها رو اینجا عوض کن.
PLAN_CATEGORY_FEATURES: dict[str, list[str]] = {
    "limitless": ["حجم بالا برای مصرف سنگین", "مناسب بازی، دانلود و کار روزانه", "انتخاب لوکیشن‌های متنوع"],
    "premium": ["اتصال پایدار و مناسب بازی", "مناسب هوش مصنوعی و امور روزمره", "انتخاب لوکیشن‌های متنوع"],
    "lite": ["اقتصادی و مناسب استفاده‌ی روزمره", "پایدار برای پیام‌رسان و مرور"],
}


def _category_block(key: str, title: str, desc: str) -> str:
    feats = PLAN_CATEGORY_FEATURES.get(key, [])
    lines = [f"<b>{_esc(title)}</b>", f"<i>{_esc(desc)}</i>"]
    lines += [f"✔️ {_esc(f)}" for f in feats]
    return "\n".join(lines)


def categories_menu_text() -> str:
    blocks = [_category_block(k, t, d) for k, t, d, _count in categories_with_plans()]
    return f"🛒 <b>خرید سرویس</b>\n{SEP}\n" + f"\n\n".join(blocks) + "\n\n👇 یکی از دسته‌ها رو انتخاب کن"


def list_active_plans_by_category(category: str) -> list[dict[str, Any]]:
    with _DB_LOCK:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT * FROM plans WHERE active = 1 AND category = ? ORDER BY price ASC, id ASC",
                (category,),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def categories_with_plans() -> list[tuple[str, str, str, int]]:
    out = []
    for key, title, desc in PLAN_CATEGORIES:
        count = len(list_active_plans_by_category(key))
        if count:
            out.append((key, title, desc, count))
    return out


def categories_inline_keyboard() -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for key, title, _desc, count in categories_with_plans():
        rows.append([InlineKeyboardButton(f"{title} ({count} پلن)", callback_data=f"cat:{key}")])
    rows.append([InlineKeyboardButton("🧩 حجم دلخواه", callback_data="gb_start:new")])
    rows.append([InlineKeyboardButton("🤔 کدوم پلن برای من مناسبه؟", callback_data="quiz:start")])
    rows.append(_home_row())
    return InlineKeyboardMarkup(rows)


def category_plans_keyboard(category: str) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for p in list_active_plans_by_category(category):
        pid = _to_non_neg_int(p.get("id"), 0)
        price_val = _to_non_neg_int(p.get("price"), 0)
        rows.append([InlineKeyboardButton(f"📦 {p['name']} | {price_val:,} تومان", callback_data=f"buy:{pid}")])
    rows.append([InlineKeyboardButton("◀️ همه‌ی دسته‌ها", callback_data="cat:back")])
    rows.append(_home_row())
    return InlineKeyboardMarkup(rows)


HOME_NAV_CALLBACK = "nav:home"


def _home_row() -> list[InlineKeyboardButton]:
    return [InlineKeyboardButton("🏠 منوی اصلی", callback_data=HOME_NAV_CALLBACK)]


def plans_inline_keyboard(
    context: ContextTypes.DEFAULT_TYPE,
    plans: list[dict[str, Any]],
    mode: str = "buy",
    target_uid: str = "",
) -> InlineKeyboardMarkup:
    buttons: list[list[InlineKeyboardButton]] = []
    base_token = _register_uid_ref(context, target_uid) if (mode == "renew" and target_uid) else ""
    if mode != "renew":
        buttons.append([InlineKeyboardButton("🤔 کدوم پلن برای من مناسبه؟", callback_data="quiz:start")])
    for p in plans:
        pid = int(p["id"])
        price_val = _to_non_neg_int(p["price"], 0)
        label = f"📦 {p['name']} | {price_val:,} تومان"
        if mode == "renew" and base_token:
            cb_data = f"rnp:{pid}:{base_token}"
        else:
            cb_data = f"buy:{pid}"
        buttons.append([InlineKeyboardButton(label, callback_data=cb_data)])

    custom_cb = "gb_start:new"
    if mode == "renew" and base_token:
        custom_cb = f"gb_start:rn:{base_token}"
    buttons.append([InlineKeyboardButton(f"🧩 حجم دلخواه (هر گیگ {PRICE_PER_GB:,} تومان)", callback_data=custom_cb)])
    buttons.append(_home_row())
    return InlineKeyboardMarkup(buttons)


def topup_inline_keyboard() -> InlineKeyboardMarkup:
    amounts = [50000, 100000, 200000, 500000]
    row1 = [InlineKeyboardButton(f"💵 {a // 1000:,} هزار تومان", callback_data=f"topup:{a}") for a in amounts[:2]]
    row2 = [InlineKeyboardButton(f"💵 {a // 1000:,} هزار تومان", callback_data=f"topup:{a}") for a in amounts[2:]]
    row3 = [InlineKeyboardButton("✏️ مبلغ دلخواه", callback_data="topup:custom")]
    return InlineKeyboardMarkup([row1, row2, row3, _home_row()])


def order_payment_keyboard(order_id: int, has_wallet_enough: bool) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if has_wallet_enough:
        rows.append([InlineKeyboardButton("💳 پرداخت از کیف پول", callback_data=f"pay_wallet:{order_id}")])
    rows.append([InlineKeyboardButton("🧾 ارسال رسید کارت‌به‌کارت", callback_data=f"send_rec:{order_id}")])
    rows.append(_home_row())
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
    svc: str = "vpn",
) -> None:
    _reset_user_flow(context)
    context.user_data["state"] = "entering_custom_gb"
    context.user_data["gb_svc"] = svc if svc in SERVICE_LABELS else "vpn"
    context.user_data["gb_digits"] = ""
    context.user_data["gb_mode"] = mode
    context.user_data["gb_target_uid"] = target_uid

    txt = render_custom_gb_invoice("", mode=mode, target_uid=target_uid, svc=svc)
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
    if mode != "renew" or not target_uid:
        if categories_with_plans():
            text = categories_menu_text()
            kb = categories_inline_keyboard()
            if update.callback_query and update.callback_query.message:
                await update.callback_query.message.reply_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
            elif update.message:
                await update.message.reply_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
            return
    plans = list_active_plans()
    if mode == "renew" and target_uid:
        title = (f"🔄 <b>تمدید سرویس</b>\n"
                 f"سرویس: {_esc(target_name or target_uid)}\n\n"
                 "یکی از پلن‌ها یا حجم دلخواه رو انتخاب کن 👇")
    else:
        title = ("🛒 <b>خرید سرویس</b>\n"
                 f"{SEP}\n"
                 "پلن آماده یا حجم دلخواه رو انتخاب کن 👇\n"
                 "<i>همه‌ی سرویس‌ها زمان و کاربر نامحدود دارن.</i>")
    kb = plans_inline_keyboard(context, plans, mode=mode, target_uid=target_uid)
    if update.callback_query and update.callback_query.message:
        await update.callback_query.message.reply_text(title, reply_markup=kb, parse_mode=ParseMode.HTML)
    elif update.message:
        await update.message.reply_text(title, reply_markup=kb, parse_mode=ParseMode.HTML)


async def show_wallet_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user:
        return
    ensure_user(user.id, user.username or "", _user_display_name(user))
    bal = get_wallet_balance(user.id)
    txt = (
        "💰 <b>کیف پول</b>\n"
        f"{SEP}\n"
        f"موجودی: <b>{bal:,} تومان</b>\n\n"
        "برای افزایش موجودی، یکی از مبالغ زیر رو انتخاب کن یا مبلغ دلخواه بفرست 👇"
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
            await update.message.reply_text("📭 هنوز سرویسی توی ربات نداری.\nاز «🛒 خرید سرویس» شروع کن.")
        return

    shown = services[:10]
    usages = await asyncio.gather(*(fetch_service_usage(str(s["panel_uid"])) for s in shown))
    lines = ["📱 <b>سرویس‌های من</b>\n"]
    buttons: list[list[InlineKeyboardButton]] = []
    for idx, (s, usage) in enumerate(zip(shown, usages), start=1):
        lines.append(f"{idx}. <b>{_esc(s['service_name'])}</b>")
        lines.append(f"   شناسه: <code>{_esc(s['panel_uid'])}</code>")
        if usage:
            lines.append(f"   {_esc(_usage_line(usage))}")
        if s.get("config_link"):
            lines.append(f"   لینک: <code>{_esc(s['config_link'])}</code>")
        token = _register_uid_ref(context, str(s["panel_uid"]))
        buttons.append([InlineKeyboardButton(
            f"📊 حجم و انقضای {str(s['service_name'])[:24]}", callback_data=f"svc_usage:{token}"
        )])
    buttons.append(_home_row())
    if update.message:
        await update.message.reply_text(
            "\n".join(lines),
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(buttons),
        )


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

    buttons.append(_home_row())
    await update.message.reply_text(
        "🔄 سرویسی که می‌خوای تمدید کنی رو انتخاب کن 👇",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


def _order_summary_markup(order: dict[str, Any], wallet_bal: int) -> InlineKeyboardMarkup:
    order_id = int(order["id"])
    amount = _to_non_neg_int(order.get("amount"), 0)
    has_enough = amount > 0 and wallet_bal >= amount
    return order_payment_keyboard(order_id, has_enough)


async def _send_order_summary(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    plan_data: dict[str, Any],
    mode: str = "new",
    target_uid: str = "",
    svc: str = "vpn",
) -> None:
    resolved_uid = resolve_user_service_uid(user_id, target_uid) if mode == "renew" else ""
    if mode == "renew" and not resolved_uid:
        if update.callback_query and update.callback_query.message:
            await update.callback_query.message.reply_text("⚠️ سرویس برای تمدید پیدا نشد.\nلطفاً دوباره از «🔄 تمدید سرویس» شروع کن.")
        elif update.message:
            await update.message.reply_text("⚠️ سرویس برای تمدید پیدا نشد.\nلطفاً دوباره از «🔄 تمدید سرویس» شروع کن.")
        return

    disc = price_with_discount(user_id, _to_non_neg_int(plan_data["price"], 0))
    plan_data = {**plan_data, "price": disc["final"]}
    order_id = create_order(user_id, plan_data, mode=mode, target_panel_uid=resolved_uid, svc=svc)
    if disc["code"]:
        consume_discount_code(user_id, disc["code"], order_id)
    wallet_bal = get_wallet_balance(user_id)
    amount = _to_non_neg_int(plan_data["price"], 0)
    gb_val = _to_non_neg_int(plan_data["gb"], 0)
    days_val = _to_non_neg_int(plan_data["days"], 0)
    has_enough = amount > 0 and wallet_bal >= amount

    _reset_user_flow(context)
    context.user_data["state"] = "waiting_order_receipt"
    context.user_data["active_order_id"] = order_id

    disc_txt = ""
    if disc["pct"] and disc["base"] > disc["final"]:
        label = (f"🏷 کد تخفیف ({disc['pct']}٪)" if disc["source"] == "code"
                 else f"🏅 تخفیف سطح {_esc(disc['tier_name'])} ({disc['pct']}٪)")
        disc_txt = (
            f"💲 قیمت اصلی: <s>{disc['base']:,} تومان</s>\n"
            f"{label}: <b>-{disc['base'] - disc['final']:,} تومان</b>\n"
        )
    if disc["dropped"]:
        disc_txt += f"ℹ️ {_esc(disc['dropped'])}\n"
    txt = (
        f"🧾 <b>پیش‌فاکتور سفارش #{order_id}</b>\n"
        f"{SEP}\n"
        f"📦 پلن: {_esc(plan_data['name'])}\n"
        f"💾 حجم: <b>{gb_val:,} گیگ</b>\n"
        f"🕒 زمان: <b>{_format_time_limit(days_val)}</b>\n"
        f"👥 کاربر: <b>{_format_user_limit()}</b>\n"
        f"{SEP}\n"
        f"{disc_txt}"
        f"💵 قابل پرداخت: <b>{amount:,} تومان</b>\n"
        f"💰 موجودی کیف پول: <b>{wallet_bal:,} تومان</b>\n"
        f"{SEP}\n"
        "👇 روش پرداخت رو انتخاب کن.\n"
        "یا رسید کارت‌به‌کارت رو همین‌جا بفرست:\n"
        f"💳 شماره کارت: <code>{_esc(CARD_NUMBER)}</code>\n"
        f"👤 به نام: {_esc(CARD_HOLDER)}"
    )
    order_row = get_order(order_id) or {"id": order_id, "amount": amount, "mode": mode}
    kb = _order_summary_markup(order_row, wallet_bal)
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
            await update.callback_query.message.reply_text("⚠️ این پلن در حال حاضر در دسترس نیست.")
        return
    await _send_order_summary(update, context, user.id, plan, mode=mode, target_uid=target_uid)


async def begin_custom_gb_order(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    gb_amount: int,
    mode: str = "new",
    target_uid: str = "",
    svc: str = "vpn",
) -> None:
    user = update.effective_user
    if not user:
        return
    if gb_amount <= 0:
        if update.callback_query and update.callback_query.message:
            await update.callback_query.message.reply_text("⚠️ اول حجم رو با دکمه‌های عددی وارد کن.")
        return
    custom_plan = {
        "id": 0,
        "name": f"سرویس حجمی {gb_amount:,} گیگ",
        "days": 0,
        "gb": gb_amount,
        "price": gb_amount * price_per_gb(svc),
    }
    await _send_order_summary(update, context, user.id, custom_plan, mode=mode, target_uid=target_uid, svc=svc)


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


def _record_receipt_msg(item_key: str, chat_id: int, message_id: int, caption: str) -> None:
    with _DB_LOCK:
        conn = _connect()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO admin_receipt_msgs (item_key, chat_id, message_id, caption) VALUES (?, ?, ?, ?)",
                (item_key, chat_id, message_id, caption[:1000]),
            )
            conn.commit()
        finally:
            conn.close()


async def _finish_receipt_copies(context: ContextTypes.DEFAULT_TYPE, item_key: str, suffix: str, q) -> None:
    """بعد از تصمیم یه مدیر، نسخه‌ی بقیه‌ی مدیرها رو هم بروز می‌کنه و دکمه‌هاشون رو برمی‌داره."""
    keep_chat = q.message.chat_id if q and q.message else None
    keep_msg = q.message.message_id if q and q.message else None
    with _DB_LOCK:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT chat_id, message_id, caption FROM admin_receipt_msgs WHERE item_key = ?", (item_key,)
            ).fetchall()
            conn.execute("DELETE FROM admin_receipt_msgs WHERE item_key = ?", (item_key,))
            conn.commit()
        finally:
            conn.close()
    for r in rows:
        if r["chat_id"] == keep_chat and r["message_id"] == keep_msg:
            continue
        try:
            await context.bot.edit_message_caption(
                chat_id=r["chat_id"],
                message_id=r["message_id"],
                caption=(r["caption"] + suffix)[:1024],
            )
        except TelegramError:
            try:
                await context.bot.edit_message_reply_markup(
                    chat_id=r["chat_id"], message_id=r["message_id"], reply_markup=None
                )
            except TelegramError:
                pass


async def _notify_admins_photo(
    context: ContextTypes.DEFAULT_TYPE,
    file_id: str,
    caption: str,
    reply_markup: InlineKeyboardMarkup,
    item_key: str = "",
) -> None:
    if not ADMIN_IDS:
        log.warning("ADMIN_IDS is empty; receipt notification was not sent to any admin.")
        return
    for adm_id in ADMIN_IDS:
        try:
            sent = await context.bot.send_photo(
                chat_id=adm_id,
                photo=file_id,
                caption=caption[:1024],
                reply_markup=reply_markup,
            )
            if item_key and sent:
                _record_receipt_msg(item_key, sent.chat_id, sent.message_id, caption)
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
        await _notify_admins_photo(context, file_id, caption, admin_topup_keyboard(topup_id), item_key=f"top:{topup_id}")
        return

    oid = _to_pos_int(context.user_data.get("active_order_id"))
    if oid is not None:
        order = get_order(oid)
        if not order or _to_pos_int(order.get("user_id")) != user.id:
            _reset_user_flow(context)
            await msg.reply_text("⚠️ سفارش پیدا نشد. لطفاً دوباره از منوی خرید اقدام کنید.")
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
            await _notify_admins_photo(context, file_id, caption, admin_order_keyboard(oid), item_key=f"ord:{oid}")
        else:
            await msg.reply_text("⚠️ ثبت رسید انجام نشد. لطفاً دوباره عکس را بفرستید یا با پشتیبانی تماس بگیرید.")
        return

    if state == "entering_custom_gb":
        await msg.reply_text("اول حجم رو تأیید کن تا سفارش ساخته بشه، بعد رسید رو بفرست.")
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

    if state == "waiting_gift_code" and _gift_visible(user.id):
        context.user_data["state"] = ""
        code = text.translate(_DIGIT_MAP).replace(" ", "").upper()
        fails = int(context.user_data.get("gift_fails") or 0)
        if fails >= GIFT_MAX_FAILS:
            await msg.reply_text("تعداد تلاش‌های ناموفق زیاد بود. بعداً دوباره امتحان کنید.", reply_markup=main_reply_keyboard(update))
            return
        ok, amount, err = redeem_gift_code(code, user.id)
        if not ok:
            context.user_data["gift_fails"] = fails + 1
            await msg.reply_text(f"❌ {err}", reply_markup=main_reply_keyboard(update))
            return
        bal = get_wallet_balance(user.id)
        await msg.reply_text(
            f"✅ کارت هدیه فعال شد و {amount:,} تومان به کیف پولتون اضافه شد.\n💰 موجودی فعلی: {bal:,} تومان",
            reply_markup=main_reply_keyboard(update),
        )
        return

    if text == GIFT_CARD_BUTTON and _gift_visible(user.id):
        _reset_user_flow(context)
        context.user_data["state"] = "waiting_gift_code"
        await msg.reply_text("🎁 کد کارت هدیه‌ت رو بفرست.\nبرای لغو /cancel بزن.")
        return

    if state == "waiting_custom_topup":
        digits = text.translate(_DIGIT_MAP).replace(",", "").replace("٬", "").replace(" ", "")
        amount = _to_pos_int(digits)
        if amount is None:
            await msg.reply_text("⚠️ مبلغ رو به صورت عدد مثبت (تومان) بفرست.\nبرای لغو /cancel بزن.")
            return
        await start_topup_flow(update, context, amount)
        return

    if state == "waiting_discount_code":
        context.user_data["state"] = ""
        code = _normalize_code(text)
        problem = code_problem(user.id, code) if code else "❌ کدی وارد نشده است."
        if problem:
            await msg.reply_text(problem, reply_markup=main_reply_keyboard(update))
            return
        set_pending_code(user.id, code)
        row = get_discount_code(code) or {"percent": 0}
        await msg.reply_text(
            f"✅ کد {code} ثبت شد. روی سفارش بعدیتون {int(row['percent'])}٪ تخفیف می‌ده "
            "(اگه از تخفیف سطحتون بیشتر باشه).",
            reply_markup=main_reply_keyboard(update),
        )
        return

    if text == ACCOUNT_BUTTON:
        _reset_user_flow(context)
        await show_account(update, context)
        return

    if text == "🛒 خرید سرویس":
        _reset_user_flow(context)
        await show_plans_menu(update, context, mode="buy")
        return

    if text == ADMIN_PANEL_BUTTON and is_admin(user.id):
        _reset_user_flow(context)
        await show_admin_panel(update, context)
        return

    if text == FREE_SUB_BUTTON:
        _reset_user_flow(context)
        await show_free_sub_menu(update, context)
        return

    if text == FREE_TEST_BUTTON:
        _reset_user_flow(context)
        await free_test_cmd(update, context)
        return

    if text == REF_BUTTON_TEXT and REF_ENABLED:
        _reset_user_flow(context)
        await show_referral_menu(update, context)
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
            f"☎️ <b>پشتیبانی</b>\nبرای ارتباط با ما، به این آیدی پیام بده:\n{_esc(SUPPORT_USERNAME)}",
            parse_mode=ParseMode.HTML,
        )
        return

    if text == "📖 راهنما":
        _reset_user_flow(context)
        await help_cmd(update, context)
        return

    _reset_user_flow(context)
    await msg.reply_text("👇 یکی از گزینه‌های منوی پایین رو انتخاب کن.", reply_markup=main_reply_keyboard(update))


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not update.message:
        return
    _reset_user_flow(context)
    ensure_user(user.id, user.username or "", _user_display_name(user))
    payload = (context.args[0] if context.args else "") or ""
    if payload == "renew":
        await show_renew_menu(update, context)
        return
    if payload == "buy":
        await show_plans_menu(update, context)
        return
    if payload.startswith("gift_"):
        code = payload[5:].strip().upper()
        ok, amount, err = redeem_gift_code(code, user.id)
        if ok:
            bal = get_wallet_balance(user.id)
            text = f"✅ کارت هدیه فعال شد و {amount:,} تومان به کیف پولتون اضافه شد.\n💰 موجودی فعلی: {bal:,} تومان"
        else:
            text = f"❌ {err}"
        await update.message.reply_text(text, reply_markup=main_reply_keyboard(update))
        return
    await _sticker_before(context.bot, update.effective_chat.id if update.effective_chat else 0)
    await update.message.reply_text(
        f"👋 <b>سلام {_esc(_user_display_name(user))} جان!</b>\n\n"
        "🌊 به Mahi Cloud خوش اومدی.\n"
        "👇 از منوی پایین یکی از گزینه‌ها رو انتخاب کن.",
        reply_markup=main_reply_keyboard(update),
        parse_mode=ParseMode.HTML,
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message or (update.callback_query.message if update.callback_query else None)
    if not msg:
        return
    txt = (
        "📖 <b>راهنما</b>\n\n"
        f"• از دکمه «🛒 خرید سرویس» می‌توانید حجم دلخواه (هر گیگ {PRICE_PER_GB:,} تومان، زمان نامحدود و بدون محدودیت کاربر) یا پلن آماده انتخاب کنید.\n"
        "• می‌توانید از موجودی کیف پول پرداخت کنید یا عکس رسید کارت‌به‌کارت بفرستید.\n"
        "• برای لغو عملیات جاری دستور /cancel را ارسال کنید.\n"
        "• مدیران: /panel_test (تست اتصال و موجودی پنل)، /panel_get مسیر (خواندن یک آدرس پنل)."
    )
    await msg.reply_text(txt, parse_mode=ParseMode.HTML)


async def support_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text(f"☎️ پشتیبانی: {_esc(SUPPORT_USERNAME)}", parse_mode=ParseMode.HTML)


async def cancel_flow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    _reset_user_flow(context)
    if update.message:
        await update.message.reply_text("✅ عملیات لغو شد.", reply_markup=main_reply_keyboard(update))


async def gift_create_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.message
    if not user or not msg:
        return
    if not is_admin(user.id):
        await msg.reply_text("این دستور مخصوص مدیران ربات است.")
        return
    args = [str(a) for a in (context.args or [])]
    usage = (
        "استفاده: /giftcreate مبلغ_به_تومان [تعداد] [post]\n"
        "مثال: /giftcreate 500000 10\n"
        "با post کارت‌ها توی کانال با دکمه‌ی فعال‌سازی هم گذاشته میشن (حداکثر ۱۰ تا)."
    )
    modes = {"post", "channel", "کانال"}
    post = any(a.lower() in modes for a in args[1:])
    rest = [a for a in args[1:] if a.lower() not in modes]
    if not args:
        await msg.reply_text(usage)
        return
    amount = _to_pos_int(args[0].translate(_DIGIT_MAP).replace(",", ""))
    count = 1
    if rest:
        count = _to_pos_int(rest[0].translate(_DIGIT_MAP)) or 0
    if not amount or not (1 <= count <= 50) or (post and count > 10):
        await msg.reply_text(usage)
        return
    if post and not REQUIRED_CHANNEL:
        await msg.reply_text("کانال تنظیم نشده؛ متغیر REQUIRED_CHANNEL را پر کنید.")
        return
    codes = create_gift_codes(amount, count, user.id)
    if not codes:
        await msg.reply_text("ساخت کدها ناموفق بود.")
        return
    lines = [f"🎁 {len(codes)} کارت هدیه‌ی {amount:,} تومانی ساخته شد:"]
    lines += [f"<code>{c}</code>" for c in codes]
    await msg.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)

    if post:
        bot_username = (context.bot.username or "").strip()
        posted = 0
        for code in codes:
            text = (
                "🎁 <b>کارت هدیه‌ای با مشخصات زیر برای شما آماده شده است:</b>\n\n"
                f"💰 هدیه موجودی: <b>{amount:,} تومان</b>\n\n"
                "برای فعال‌سازی، کد زیر را در بخش «کارت هدیه» ربات وارد کنید یا روی دکمه زیر بزنید ↓\n\n"
                f"کد: <code>{_esc(code)}</code>"
            )
            markup = InlineKeyboardMarkup(
                [[InlineKeyboardButton("✨ فعال‌سازی کارت هدیه", url=f"https://t.me/{bot_username}?start=gift_{code}")]]
            )
            try:
                await context.bot.send_message(
                    chat_id=REQUIRED_CHANNEL, text=text, parse_mode=ParseMode.HTML, reply_markup=markup
                )
                posted += 1
            except TelegramError as exc:
                log.error("Could not post gift card to channel: %s", exc)
                break
        if posted == len(codes):
            await msg.reply_text(f"📣 {posted} کارت توی کانال گذاشته شد.")
        else:
            await msg.reply_text(
                f"⚠️ فقط {posted} از {len(codes)} کارت توی کانال گذاشته شد. "
                "مطمئن شو ربات توی کانال ادمین با حق ارسال پیام است."
            )


# ---------------------------- پیام همگانی ----------------------------
# فقط یک پیش‌نمایش در انتظار تأیید، و فقط یک ارسال در حال اجرا، در کل ربات
_BC = {"seq": 0, "pending_id": 0, "pending_text": "", "pending_by": 0, "running": False}
_BC_TASKS: set = set()


def list_all_user_ids() -> list[int]:
    with _DB_LOCK:
        conn = _connect()
        try:
            return [int(r["user_id"]) for r in conn.execute("SELECT user_id FROM users").fetchall()]
        finally:
            conn.close()


async def broadcast_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.message
    if not user or not msg:
        return
    if not is_admin(user.id):
        await msg.reply_text("این دستور مخصوص مدیران ربات است.")
        return
    if _BC["running"]:
        await msg.reply_text("⏳ یک ارسال همگانی در حال انجامه. تا تموم شدنش صبر کنید.")
        return
    if _BC["pending_id"]:
        await msg.reply_text(
            "یک پیش‌نمایش دیگه منتظر تأییده. اول همون رو تأیید یا لغو کنید، بعد پیام جدید بفرستید."
        )
        return
    # متن را با فرمت HTML می‌گیریم تا bold و لینک‌ها حفظ شوند
    parts = (msg.text_html or "").split(" ", 1)
    body = parts[1].strip() if len(parts) == 2 else ""
    if not body:
        await msg.reply_text(
            "استفاده: /broadcast متن پیام\n"
            "پیام برای همه‌ی کاربرهای ربات ارسال میشه. قبل از ارسال، پیش‌نمایش نشون داده میشه."
        )
        return
    try:
        await msg.reply_text(body, parse_mode=ParseMode.HTML)
    except TelegramError:
        await msg.reply_text("❌ متن HTML نامعتبره. ممکنه تگ باز یا بسته نشده باشه.")
        return

    _BC["seq"] += 1
    _BC["pending_id"] = _BC["seq"]
    _BC["pending_text"] = body
    _BC["pending_by"] = user.id
    count = len(list_all_user_ids())
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ ارسال به همه", callback_data=f"bc_send:{_BC['pending_id']}"),
        InlineKeyboardButton("❌ لغو", callback_data=f"bc_cancel:{_BC['pending_id']}"),
    ]])
    await msg.reply_text(
        f"این پیام برای {count:,} کاربر ارسال میشه. تأیید می‌کنید؟\n"
        "با تأیید هر مدیری، پیام فقط یک بار ارسال میشه و بقیه دیگه نمی‌تونن دوباره بفرستنش.",
        reply_markup=markup,
    )


async def _run_broadcast(bot, admin_chat_id: int, body: str) -> None:
    ok = fail = 0
    try:
        for uid in list_all_user_ids():
            for _attempt in range(2):
                try:
                    await bot.send_message(chat_id=uid, text=body, parse_mode=ParseMode.HTML)
                    ok += 1
                    break
                except RetryAfter as exc:
                    await asyncio.sleep(float(exc.retry_after) + 1)
                except TelegramError:
                    fail += 1
                    break
            await asyncio.sleep(0.05)
    finally:
        _BC["running"] = False
    try:
        await bot.send_message(
            chat_id=admin_chat_id,
            text=f"📣 ارسال همگانی تمام شد.\n✅ موفق: {ok:,}\n❌ ناموفق (مثلاً ربات را بلاک کرده): {fail:,}",
        )
    except TelegramError as exc:
        log.warning("Could not send broadcast report: %s", exc)


async def broadcast_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    user = update.effective_user
    if not q or not user:
        return
    if not is_admin(user.id):
        await q.answer("فقط مدیران", show_alert=True)
        return
    action, _, raw_id = (q.data or "").partition(":")
    try:
        req_id = int(raw_id)
    except ValueError:
        req_id = 0

    # اگر این درخواست دیگه در انتظار نیست (تأیید یا لغو شده، یا پیام جدیدتری جاش اومده)
    if req_id != _BC["pending_id"] or not _BC["pending_id"]:
        await q.answer("این درخواست قبلاً تأیید یا لغو شده است.", show_alert=True)
        try:
            await q.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            pass
        return

    if action == "bc_cancel":
        _BC["pending_id"] = 0
        _BC["pending_text"] = ""
        await q.answer("لغو شد")
        try:
            await q.edit_message_text("❌ ارسال همگانی لغو شد.")
        except TelegramError:
            pass
        return

    if action == "bc_send":
        body = _BC["pending_text"]
        # قفل: از همین لحظه هیچ مدیر دیگه‌ای نمی‌تونه همین پیام رو تأیید کنه
        _BC["pending_id"] = 0
        _BC["pending_text"] = ""
        _BC["running"] = True
        await q.answer("ارسال شروع شد")
        try:
            await q.edit_message_text(
                f"⏳ ارسال شروع شد توسط یکی از مدیران. گزارشش بعد از تموم شدن میاد."
            )
        except TelegramError:
            pass
        task = asyncio.create_task(_run_broadcast(context.bot, q.message.chat_id, body))
        _BC_TASKS.add(task)
        task.add_done_callback(_BC_TASKS.discard)


# ---------------------------- لینک اشتراک مشتری (فقط مدیر) ----------------------------
def resolve_user_ref(raw: str) -> int:
    """شناسه‌ی عددی یا @username را به user_id تبدیل می‌کند؛ اگه پیدا نشد ۰."""
    raw = (raw or "").strip()
    if raw.lstrip("-").isdigit():
        return int(raw)
    if raw.startswith("@"):
        uname = raw[1:].strip().lower()
        with _DB_LOCK:
            conn = _connect()
            try:
                row = conn.execute(
                    "SELECT user_id FROM users WHERE LOWER(username) = ? LIMIT 1", (uname,)
                ).fetchone()
                return int(row["user_id"]) if row else 0
            finally:
                conn.close()
    return 0


async def user_sub_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.message
    if not user or not msg:
        return
    if not is_admin(user.id):
        await msg.reply_text("این دستور مخصوص مدیران ربات است.")
        return
    if not context.args:
        await msg.reply_text("استفاده: /usersub شناسه_کاربر یا @username\nمثال: /usersub 123456789")
        return
    target = resolve_user_ref(str(context.args[0]).translate(_DIGIT_MAP))
    if not target:
        await msg.reply_text("کاربری با این مشخصات پیدا نشد.")
        return
    services = list_user_services(target)
    if not services:
        await msg.reply_text(f"کاربر <code>{target}</code> هنوز سرویسی نداره.", parse_mode=ParseMode.HTML)
        return
    lines = [f"🔗 سرویس‌های کاربر <code>{target}</code> ({len(services)} تا):"]
    for sv in services:
        link = sv.get("config_link") or ""
        lines.append("")
        lines.append(f"🛡 <b>{_esc(sv.get('service_name') or 'سرویس')}</b>")
        lines.append(f"🆔 <code>{_esc(sv.get('panel_uid') or '-')}</code>")
        lines.append(f"<code>{_esc(link)}</code>" if link else "⚠️ لینکی ثبت نشده")
    # پیام تلگرام حداکثر ۴۰۹۶ کاراکتر داره، پس اگه طولانی بود تکه‌تکه می‌فرستیم
    chunk = ""
    for line in lines:
        if len(chunk) + len(line) + 1 > 3500:
            await msg.reply_text(chunk, parse_mode=ParseMode.HTML)
            chunk = ""
        chunk += line + "\n"
    if chunk.strip():
        await msg.reply_text(chunk, parse_mode=ParseMode.HTML)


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

    if data == "free:test":
        _reset_user_flow(context)
        await free_test_cmd(update, context)
        return

    if data == "free:dice":
        await dice_game(update, context)
        return

    if data == "free:ref":
        if REF_ENABLED:
            _reset_user_flow(context)
            await show_referral_menu(update, context)
        return

    user_id = q.from_user.id

    if data.startswith("bc_"):
        await broadcast_callback(update, context)
        return

    if data.startswith("adm:"):
        await admin_callback(update, context)
        return

    if data == REF_CLAIM_CALLBACK:
        if not REF_ENABLED:
            return
        ok, info = await claim_referral_gift(context, user_id)
        if not ok:
            await context.bot.send_message(chat_id=q.message.chat_id, text=info)
        return

    if data == CHECK_JOIN_CALLBACK:
        if await is_channel_member(context.bot, user_id):
            await context.bot.send_message(
                chat_id=q.message.chat_id,
                text="✅ عضویتت تأیید شد.\nحالا می‌تونی از ربات استفاده کنی 🎉",
                reply_markup=main_reply_keyboard(update),
            )
        else:
            await context.bot.send_message(
                chat_id=q.message.chat_id,
                text=NOT_YET_MEMBER_TEXT,
                reply_markup=_join_prompt_markup(),
            )
        return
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
                await q.message.reply_text("⌛ این دکمه منقضی شده.\nلطفاً دوباره از «🔄 تمدید سرویس» شروع کن.")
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
                render_custom_gb_invoice(cur_digits, mode=mode, target_uid=target_uid, svc=str(context.user_data.get("gb_svc") or "vpn")),
            )
        return

    if data == "gb_clr":
        context.user_data["state"] = "entering_custom_gb"
        context.user_data["gb_digits"] = ""
        mode = str(context.user_data.get("gb_mode") or "new")
        target_uid = str(context.user_data.get("gb_target_uid") or "")
        await _safe_edit_gb_message(
            q,
            render_custom_gb_invoice("", mode=mode, target_uid=target_uid, svc=str(context.user_data.get("gb_svc") or "vpn")),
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
        svc = str(context.user_data.get("gb_svc") or "vpn")
        await begin_custom_gb_order(update, context, gb_val, mode=mode, target_uid=target_uid, svc=svc)
        return

    if data == "acc:help":
        await help_cmd(update, context)
        return

    if data == "acc:ref":
        if REF_ENABLED:
            _reset_user_flow(context)
            await show_referral_menu(update, context)
        return

    if data == "acc:gift":
        if _gift_visible(user_id):
            _reset_user_flow(context)
            context.user_data["state"] = "waiting_gift_code"
            await context.bot.send_message(
                chat_id=q.message.chat_id,
                text="🎁 کد کارت هدیه‌ت رو بفرست.\nبرای لغو /cancel بزن.",
            )
        return

    if data == "acc:discount":
        _reset_user_flow(context)
        context.user_data["state"] = "waiting_discount_code"
        await context.bot.send_message(
            chat_id=q.message.chat_id,
            text="🏷 کد تخفیفتون رو بفرستید. برای لغو /cancel بزنید.",
        )
        return

    if data.startswith(QUIZ_CALLBACK_PREFIX):
        await quiz_callback(update, context, data)
        return

    if data == HOME_NAV_CALLBACK:
        _reset_user_flow(context)
        await context.bot.send_message(
            chat_id=q.message.chat_id,
            text="🏠 منوی اصلی 👇",
            reply_markup=main_reply_keyboard(update),
        )
        return

    if data == "cat:back":
        await show_plans_menu(update, context, mode="buy")
        return

    if data.startswith("cat:"):
        key = data.split(":", 1)[1]
        if key not in PLAN_CATEGORY_KEYS:
            return
        info = next((t for t in PLAN_CATEGORIES if t[0] == key), None)
        plans_here = list_active_plans_by_category(key)
        if not info or not plans_here:
            await q.message.reply_text("⚠️ فعلاً پلنی توی این دسته نیست.")
            return
        text = f"{_category_block(key, info[1], info[2])}\n{SEP}\nپلن مورد نظرت رو انتخاب کن 👇"
        await q.message.reply_text(text, reply_markup=category_plans_keyboard(key), parse_mode=ParseMode.HTML)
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

    if data.startswith("svc_usage:"):
        token = data.split(":", 1)[1]
        uid = _lookup_uid_ref(context, user_id, token)
        if not uid or not resolve_user_service_uid(user_id, uid):
            await q.message.reply_text("❌ این سرویس دیگر در حساب شما پیدا نشد.")
            return
        usage = await fetch_service_usage(uid, fresh=True)
        if usage:
            text = "📊 " + _usage_line(usage)
        else:
            text = "📊 اطلاعات حجم و انقضا فعلاً از پنل در دسترس نیست. کمی بعد دوباره امتحان کنید."
        await q.message.reply_text(text)
        return

    if data.startswith("rns:"):
        raw_token = data.split(":", 1)[1].strip()
        if raw_token:
            full_uid = _lookup_uid_ref(context, user_id, raw_token)
            if full_uid:
                await show_plans_menu(update, context, mode="renew", target_uid=full_uid, target_name=full_uid)
            else:
                await q.message.reply_text("⌛ این دکمه منقضی شده.\nلطفاً دوباره از «🔄 تمدید سرویس» شروع کن.")
        return

    if data.startswith("rnp:"):
        parts = data.split(":", 2)
        if len(parts) == 3:
            pid = _to_pos_int(parts[1])
            puid = _lookup_uid_ref(context, user_id, parts[2].strip())
            if pid is not None and puid:
                await begin_buy(update, context, pid, mode="renew", target_uid=puid)
            else:
                await q.message.reply_text("⌛ این دکمه منقضی شده.\nلطفاً دوباره از «🔄 تمدید سرویس» شروع کن.")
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
            await q.message.reply_text("⚠️ سفارش پیدا نشد.")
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
            await q.message.reply_text("⏳ پرداخت این سفارش در حال انجامه، چند لحظه صبر کن.")
            return
        _WALLET_PAYING.add(order_id)
        try:
            order = get_order(order_id)
            if not order or _to_pos_int(order.get("user_id")) != user_id:
                await q.message.reply_text("⚠️ سفارش پیدا نشد.")
                return
            if order["status"] not in ("awaiting_receipt", "pending_review"):
                await q.message.reply_text("⚠️ این سفارش با کیف پول قابل پرداخت نیست.")
                return

            amt = _to_non_neg_int(order["amount"], 0)
            if amt <= 0 or not adjust_wallet_balance(user_id, -amt):
                await q.message.reply_text("⚠️ موجودی کیف پولت کافی نیست.\nاول کیف پول رو شارژ کن.")
                return

            try:
                ok, msg_txt = await fulfill_order_on_panel(context, order_id)
            except Exception as exc:  # noqa: BLE001
                log.exception("fulfill_order_on_panel crashed for order %s", order_id)
                ok, msg_txt = False, str(exc)

            if ok:
                _reset_user_flow(context)
                await q.message.reply_text("✅ پرداخت از کیف پول انجام شد و سرویس شما فعال شد.")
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
                await _finish_receipt_copies(context, f"ord:{item_id}", "\n\n✅ توسط یکی از مدیرها تایید و فعال شد", q)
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
                await _finish_receipt_copies(context, f"ord:{item_id}", "\n\n❌ توسط یکی از مدیرها رد شد", q)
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
                await _finish_receipt_copies(context, f"top:{item_id}", "\n\n✅ توسط یکی از مدیرها تایید شد", q)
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
                await _finish_receipt_copies(context, f"top:{item_id}", "\n\n❌ توسط یکی از مدیرها رد شد", q)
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
    _migrate_db()
    _init_feature_tables()
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .concurrent_updates(True)
        .post_init(_post_init)
        .post_shutdown(_post_shutdown)
        .build()
    )

    # حالت تعمیر (قبل از قفل کانال)، سپس قفل عضویت کانال
    app.add_handler(TypeHandler(Update, maintenance_gate), group=-2)
    app.add_handler(TypeHandler(Update, channel_gate), group=-1)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("support", support_cmd))
    app.add_handler(CommandHandler("cancel", cancel_flow))
    app.add_handler(CommandHandler("panel_test", panel_test_cmd))
    app.add_handler(CommandHandler("panel_get", panel_get_cmd))
    app.add_handler(CommandHandler("giftcreate", gift_create_cmd))
    app.add_handler(CommandHandler("broadcast", broadcast_cmd))
    app.add_handler(CommandHandler("usersub", user_sub_cmd))
    app.add_handler(CommandHandler("maintenance", maintenance_cmd))
    app.add_handler(CommandHandler("backup", backup_cmd))
    app.add_handler(CommandHandler("stickeroff", stickeroff_cmd))
    app.add_handler(CommandHandler("admin", lambda u, c: show_admin_panel(u, c)))
    app.add_handler(MessageHandler(filters.Sticker.ALL, sticker_capture))
    app.add_handler(CommandHandler("discount", discount_cmd))
    app.add_handler(CommandHandler("plancat", plancat_cmd))
    app.add_handler(CommandHandler("emojiid", emojiid_cmd))
    app.add_handler(MessageHandler(filters.Entity("custom_emoji"), emoji_id_capture), group=-3)

    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_error_handler(_error_handler)

    if REQUIRED_CHANNEL:
        log.info("Channel lock enabled for %s", REQUIRED_CHANNEL)
    log.info("Bot started.")
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
