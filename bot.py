import base64
import asyncio
import json
import io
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


def _load_emoji_map() -> dict[str, str]:
    # JSON مثل {"check": "شناسه", "lite": "شناسه"}: برای ایموجی‌های سفارشی داخل متن پیام‌ها
    raw = os.getenv("EMOJI_MAP", "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except Exception:
        log.warning("EMOJI_MAP is not valid JSON; ignored")
        return {}


EMOJI_MAP = _load_emoji_map()


def ce(name: str, fallback: str) -> str:
    # ایموجی سفارشی اگه شناسه داشته باشه، وگرنه همون ایموجی معمولی
    eid = EMOJI_MAP.get(name)
    if eid:
        return f'<tg-emoji emoji-id="{eid}">{fallback}</tg-emoji>'
    return fallback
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
# قیمت هر گیگ به تفکیک دسته: دکمه‌ی Premium و Lite کیپد را با این قیمت باز می‌کنند
CATEGORY_GB_PRICES: dict[str, int] = {"lite": 4000, "premium": 8000}
_cgp_raw = (os.getenv("CATEGORY_GB_PRICES", "") or "").strip()
if _cgp_raw:
    try:
        _cgp = json.loads(_cgp_raw)
        if isinstance(_cgp, dict):
            _parsed = {str(k): int(v) for k, v in _cgp.items() if int(v) > 0}
            if _parsed:
                CATEGORY_GB_PRICES = _parsed
    except (ValueError, TypeError):
        log.warning("CATEGORY_GB_PRICES is not valid JSON; using defaults")


def category_gb_price(cat: str) -> int:
    """قیمت هر گیگ یک دسته: اول تنظیم ادمین (/gbprice)، بعد مقدار پیش‌فرض/محیطی."""
    try:
        raw = get_setting(f"gb_price:{cat}", "")
        if raw and int(raw) > 0:
            return int(raw)
    except (ValueError, TypeError):
        pass
    return CATEGORY_GB_PRICES.get(cat, PRICE_PER_GB)


# ---------------- انتخاب لوکیشن تک‌لوکیشن (Lite) ----------------
# پیش‌فرض خاموش است تا وقتی کلید لوکیشن پنل مشخص نشده، ترکیه فروخته نشه.
LITE_TURKEY_ENABLED = (os.getenv("LITE_TURKEY_ENABLED", "0") or "0").strip().lower() in ("1", "true", "yes", "on")
# نام فیلدی که لوکیشن را به پنل می‌فرستد و مقدارهایش (قابل تنظیم با env)
LOCATION_PAYLOAD_KEY = (os.getenv("LOCATION_PAYLOAD_KEY", "location") or "location").strip()
LOCATION_VALUES: dict[str, str] = {"de": "de", "tr": "tr"}
try:
    _loc_env = json.loads(os.getenv("LOCATION_VALUES", "") or "{}")
    if isinstance(_loc_env, dict) and _loc_env:
        LOCATION_VALUES = {str(k): str(v) for k, v in _loc_env.items()}
except (ValueError, TypeError):
    pass
LOCATION_LABELS: dict[str, str] = {"de": "🇩🇪 آلمان", "tr": "🇹🇷 ترکیه"}
_ORDER_LOC_READY = False


def _ensure_order_location_col() -> None:
    global _ORDER_LOC_READY
    if _ORDER_LOC_READY:
        return
    with _DB_LOCK:
        conn = _connect()
        try:
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(orders)").fetchall()}
            if "location" not in cols:
                conn.execute("ALTER TABLE orders ADD COLUMN location TEXT NOT NULL DEFAULT ''")
                conn.commit()
            _ORDER_LOC_READY = True
        finally:
            conn.close()


def price_per_gb(svc: str) -> int:
    if ":" in str(svc):
        cat = str(svc).split(":", 1)[1]
        if cat in CATEGORY_GB_PRICES:
            return category_gb_price(cat)
    return PRICE_PER_GB


def _gb_price_label() -> str:
    return f"{PRICE_PER_GB:,} ت"
MIN_TOPUP = _env_int("MIN_TOPUP", 10000)
CARD_NUMBER = os.getenv("CARD_NUMBER", "0000-0000-0000-0000")
CARD_HOLDER = os.getenv("CARD_HOLDER", "نام صاحب کارت")
SUPPORT_USERNAME = os.getenv("SUPPORT_USERNAME", "@support")
SUPPORT_CHAT_ID = _env_int("SUPPORT_CHAT_ID", 0)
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
SEP = "✦ ┄┄┄┄┄┄┄┄┄┄┄┄┄┄ ✦"
# بنر خوش‌آمدگویی (PNG، base64)
WELCOME_GIF_B64 = (
    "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48ctIktmQbmyZRYrMmtOwbmz5xQoQosejcKB6dOoHTxYzbr1wtewY8eeSLs2bY24NYbcHfKk75Itg6+cSTxmzuM2fSr/SbR5UaTQZzSdLrX61etcuYbdbrb7Wbbg28b/jWu3vN7zePv6FSy4sGHEhxczfkzfheTIl/Nj1rzis3/SAKqQWmqtFbiaBLIlqKBstjXYYG4QWsTbhB799ptwGBanIXIcLteTc85FB910TVUn1XVXZafddmB51114MKI1Hnnl1YXeeeqx1557JcBHgnzz1dfYffjpVxl/mfn3GYCjCTjgaQYWKMGUC1ZpJUEOZjlRhFxSSKGFF2IYnIbEcYichzyBGKKIR5G4lIlRoWiVilux2KKLZcUY44xw1WjjjXn1peOOhfn4I5BCQnafkUciqaRnTI72JGpRtjYllVdmyqCWnD7EJYReTgimb2KOSeZMZh6H5k5qEsVmm24q/wUnVHJWRadWdnqFp1l6hsfnW37SBWiggg46GI8+AqlYokMSyShljj7aWaShOTlppaxdeqmm3DLUaaef5haqqKOaVCpLp6KaKk6rMtdqUK8aFauss05VK1a3dpWrWLuO1auvvwY717DpFWssjz0miyizRLbw7H78ScsZtaFNahq2B2o7ZQTddlzQt+CGi9u4u5Vr7rnDpQvTuuyu+u5Q8Uo3b7334nvrvvz2K8O/bP3qlsB3EZyjsSYgq7B8zDY72bNI9icxxaVZrBrGGksQwdUeZw0ypyLrRjJIJgOHskoqG8dyci6//Nyr8zpF87356purzjvzrJbPcglMcAhDH/9sdGLKJt3ww9E+Ta21T2L8QNVWX81x1txurWXXGX3dW9goja1D2SufrVPaasfcdr321ho3znTbLV7Awe7d96AIGxo4w84yXfijUEs9daWMO+445JlKniXllVteIeY7aO4S5zR53q67L4s+89tynr4v3XWr/gHeQLtuMOzuyb4w7Uvbvpnhh0uteNW+Xw0BBMBbKbyDxF9k/EfIK785855/jqbaa2PT6KhXvXyhTmfak5HPuie07+kodvBR1ggEVztGNU1ioEmfxdbHPt+9733xU9D8HlQ/Cd2PI8hLnvL41792ATCA0RngrGpmvbkhMIHbW6DehvU68BXqaEES0uD/zHc+aeVOfVTTWPsi8EEQhhA2IyRhCU+IwvytkIVne94LpRcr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"
)
WELCOME_BANNER_B64 = WELCOME_GIF_B64  # سازگاری با نام قبلی  # جداکننده‌ی بخش‌های پیام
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


def _format_user_limit(category: str = "") -> str:
    """فقط پلن‌های دسته‌ی limitless محدودیت کاربر (۱ کاربر) دارند؛ بقیه بدون محدودیت."""
    return "۱ کاربر" if str(category or "").lower() == "limitless" else "بدون محدودیت"


def _plan_category_by_id(plan_id: int) -> str:
    if not plan_id:
        return ""
    with _DB_LOCK:
        conn = _connect()
        try:
            row = conn.execute("SELECT category FROM plans WHERE id = ?", (int(plan_id),)).fetchone()
            return str(row["category"] or "") if row else ""
        finally:
            conn.close()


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


def get_service_link(user_id: int, panel_uid: str) -> str:
    """لینک اتصال یک سرویس کاربر را از جدول سرویس‌ها (یا سفارش‌ها) می‌خواند."""
    try:
        with _DB_LOCK:
            conn = _connect()
            try:
                row = conn.execute(
                    "SELECT config_link FROM services WHERE user_id = ? AND panel_uid = ? "
                    "AND config_link != '' LIMIT 1",
                    (user_id, panel_uid),
                ).fetchone()
                if not row:
                    row = conn.execute(
                        "SELECT config_link FROM orders WHERE user_id = ? AND panel_uid = ? "
                        "AND config_link != '' ORDER BY id DESC LIMIT 1",
                        (user_id, panel_uid),
                    ).fetchone()
                return str(row["config_link"]) if row else ""
            finally:
                conn.close()
    except sqlite3.Error:
        return ""


def copy_link_markup(panel_uid: str, link: str) -> InlineKeyboardMarkup | None:
    """دکمه‌ی «کپی لینک اتصال» زیر پیام تحویل سرویس."""
    if not link or not panel_uid:
        return None
    data = f"cpl:{panel_uid}"
    if len(data.encode("utf-8")) > 64:
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton("📋 کپی لینک اتصال", callback_data=data)]])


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
    svc = str(svc or "vpn").split(":", 1)[0]
    _ensure_order_location_col()
    with _DB_LOCK:
        conn = _connect()
        try:
            cur = conn.execute(
                "INSERT INTO orders (user_id, plan_id, plan_name, gb, days, amount, status, mode, "
                "target_panel_uid, created_at, svc, location) VALUES (?, ?, ?, ?, ?, ?, 'awaiting_receipt', ?, ?, ?, ?, ?)",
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
                    str(plan_data.get("location") or ""),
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
            await context.bot.send_message(
                chat_id=user_id, text="\n".join(lines), parse_mode=ParseMode.HTML,
                reply_markup=copy_link_markup(panel_uid or "", link or ""),
            )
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
        f"🎁 <b>دعوت دوستان</b>\n"
        f"{SEP}\n"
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
    if _is_limitless_order(order):
        gb = LIMITLESS_PANEL_VOLUME_GB
    else:
        gb = _to_gb_value(order.get("gb"), 1)
    mode = str(order.get("mode") or "new")
    target_uid = str(order.get("target_panel_uid") or "").strip()

    if gb <= 0 and not _is_limitless_order(order):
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
    _loc = str(order.get("location") or "")
    if LITE_TURKEY_ENABLED and _loc in LOCATION_VALUES:
        payload[LOCATION_PAYLOAD_KEY] = LOCATION_VALUES[_loc]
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
MAINT_BACK_TEXT = "✅ ربات دوباره در دسترس است\nبه‌روزرسانی تموم شد. ممنون از صبرتون 🙏"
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
    now = int(time.time())
    with _DB_LOCK:
        conn = _connect()
        try:
            rows = [dict(r) for r in conn.execute(
                "SELECT user_id, name, created_at FROM users"
            ).fetchall()]
            # آخرین سفارش تکمیل‌شده‌ی هر کاربر (ردیف‌ها به ترتیب id؛ آخری برنده است)
            latest: dict[int, dict[str, Any]] = {}
            for o in conn.execute(
                "SELECT user_id, created_at, COALESCE(days, 30) AS days FROM orders "
                "WHERE status = 'completed' ORDER BY id"
            ).fetchall():
                latest[int(o["user_id"])] = dict(o)
        finally:
            conn.close()
    sent = 0
    for r in rows:
        uid = int(r["user_id"])
        lo = latest.get(uid)
        if lo:
            expiry = int(lo["created_at"] or 0) + int(lo["days"]) * 86400
            if expiry > now:
                continue  # اشتراک فعال دارد؛ پیام یادآوری نمی‌رود
            last_ts = expiry  # شمارش از تاریخ اتمام اشتراک
        else:
            last_ts = int(r["created_at"] or 0)  # هیچ خریدی نداشته؛ از روز ورود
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
        "یکی از گزینه‌ها رو انتخاب کن 👇\n"
        "<i>هر حساب فقط یک‌بار از تست رایگان استفاده می‌کند.</i>",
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
        await msg.reply_text("⏳ <b>تست رایگانت در حال ساخته شدنه</b>\nچند ثانیه دیگه صبر کن 🙏")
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
        await msg.reply_text("⚠️ <b>ساخت تست رایگان انجام نشد</b>\nکمی بعد دوباره امتحان کن یا با پشتیبانی در تماس باش.")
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
    await msg.reply_text(
        "\n".join(lines), parse_mode=ParseMode.HTML,
        reply_markup=copy_link_markup(panel_uid or "", link or ""),
    )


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
            await msg.reply_text("⚠️ <b>ساخت جایزه انجام نشد</b>\nکمی بعد دوباره امتحان کن یا با پشتیبانی در تماس باش.")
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
        await msg.reply_text(
            "\n".join(lines), parse_mode=ParseMode.HTML,
            reply_markup=copy_link_markup(panel_uid or "", link or ""),
        )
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
    vol_label = "نامحدود" if _is_limitless_order(order) else f"{gb_val}GB"
    service_name = f"{plan_name} ({vol_label} | {_format_time_limit(days_val)})"
    if not complete_order(order_id, link, panel_uid, service_name, mode=mode):
        return False, "ثبت نهایی سفارش در دیتابیس انجام نشد."

    msg_lines = [
        "✅ <b>سرویس شما فعال شد!</b>",
        f"📦 پلن: {_esc(plan_name)}",
        f"💾 حجم: {'نامحدود' if _is_limitless_order(order) else f'{gb_val:,} گیگ'}",
        f"🕒 زمان: {_format_time_limit(days_val)}",
        f"👥 محدودیت کاربر: {_format_user_limit(_plan_category_by_id(_to_non_neg_int(order.get('plan_id'), 0)))}",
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
                reply_markup=copy_link_markup(panel_uid or "", link or ""),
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
    "🔒 هنوز عضو کانال نشدی\nاول عضو شو، بعد دوباره «✅ عضو شدم» رو بزن."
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
        "🕒 زمان: <b>تا اتمام حجم</b>\n"
        "👥 کاربر: <b>بدون محدودیت</b>\n"
        f"{SEP}\n"
        f"💵 مبلغ: <b>{amount_display}</b>\n"
        f"🏷 هر گیگ: <b>{price_per_gb(svc):,} تومان</b>\n"
        f"{SEP}\n"
        "👇 حجمی که می‌خوای رو با دکمه‌های زیر انتخاب کن."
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
    lines = ["🆔 <b>شناسه‌ی ایموجی‌های سفارشی</b>", SEP]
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


async def plannew_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # /plannew نام|گیگ|روز|قیمت|دسته  (دسته: limitless | premium | lite)
    user = update.effective_user
    msg = update.message
    if not user or not msg or not is_admin(user.id):
        return
    usage = (
        "استفاده:\n/plannew نام|گیگ|روز|قیمت|دسته\n"
        "مثال:\n/plannew Premium 50|50|30|500000|premium\n"
        "دسته: limitless | premium | lite"
    )
    raw = (msg.text or "").split(maxsplit=1)
    if len(raw) < 2:
        await msg.reply_text(usage)
        return
    fields = [x.strip() for x in raw[1].split("|")]
    if len(fields) != 5:
        await msg.reply_text(usage)
        return
    name, gb_s, days_s, price_s, cat = fields
    cat = cat.lower()
    if cat not in PLAN_CATEGORY_KEYS:
        await msg.reply_text("❌ دسته باید یکی از limitless، premium یا lite باشد.")
        return
    try:
        gb = int(gb_s.translate(_DIGIT_MAP).replace(",", ""))
        days = int(days_s.translate(_DIGIT_MAP))
        price = int(price_s.translate(_DIGIT_MAP).replace(",", ""))
    except ValueError:
        await msg.reply_text("❌ گیگ، روز و قیمت باید عدد باشند.")
        return
    if not name or gb <= 0 or days <= 0 or price < 0:
        await msg.reply_text("❌ مقادیر معتبر نیستند.")
        return
    with _DB_LOCK:
        conn = _connect()
        try:
            cur = conn.execute(
                "INSERT INTO plans (name, gb, days, price, active, category) VALUES (?, ?, ?, ?, 1, ?)",
                (name, gb, days, price, cat),
            )
            conn.commit()
            new_id = cur.lastrowid
        finally:
            conn.close()
    await msg.reply_text(f"✅ پلن ساخته و فعال شد (شناسه {new_id}): {name} | {gb} گیگ | {days} روز | {price:,} تومان | {cat}")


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
        "👤 <b>حساب من</b>",
        SEP,
        f"🆔 شناسه: <code>{user.id}</code>",
        f"💰 موجودی: <b>{get_wallet_balance(user.id):,} تومان</b>",
        f"📱 سرویس‌های فعال: <b>{len(services)}</b>",
        f"🛍 مجموع خرید: <b>{tier['total']:,} تومان</b>",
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
# ---- Limitless: صفحه‌ی انتخاب مدت (۱ کاربر، سقف حجم، قیمت خطی هر ۳۰ روز) ----
LIMITLESS_GB = 140            # سقف حجم هر دوره؛ با قیمت ۴۲۰ هزار تومان تا ۱۴۰ گیگ سودده است
LIMITLESS_PRICE_30D = 430000  # قیمت ۳۰ روز برای ۱ کاربر
LIMITLESS_STEP_DAYS = 30
LIMITLESS_MAX_DAYS = 360
LIMITLESS_MAX_USERS = 4
# مقداری که برای حجم نامحدود به API پنل فرستاده می‌شود (باید با پشتیبانی nyxcraft تعیین شود)
LIMITLESS_PANEL_VOLUME_GB = _env_int("LIMITLESS_PANEL_VOLUME_GB", 0)


def _is_limitless_order(order: dict[str, Any]) -> bool:
    return str(order.get("plan_name") or "").startswith("Limitless")


def _limitless_users(context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        u = int(context.user_data.get("lim_users") or 1)
    except (TypeError, ValueError):
        u = 1
    return min(LIMITLESS_MAX_USERS, max(1, u))


def _limitless_days(context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        d = int(context.user_data.get("lim_days") or LIMITLESS_STEP_DAYS)
    except (TypeError, ValueError):
        d = LIMITLESS_STEP_DAYS
    return min(LIMITLESS_MAX_DAYS, max(LIMITLESS_STEP_DAYS, d))


def _limitless_price(days: int, users: int = 1) -> int:
    return int(round(LIMITLESS_PRICE_30D * users * days / LIMITLESS_STEP_DAYS))


def limitless_text(days: int, users: int = 1) -> str:
    return (
        f"♾ <b>Limitless</b>\n"
        f"{SEP}\n"
        "💾 حجم: <b>نامحدود</b>\n"
        f"🕒 زمان: <b>{days} روز</b>\n"
        f"👥 محدودیت کاربر: <b>{users} کاربر</b>\n"
        f"{SEP}\n"
        f"💵 مبلغ: <b>{_limitless_price(days, users):,} تومان</b>\n"
        f"{SEP}\n"
        "👇 مدت و تعداد کاربر را تنظیم کن و تایید بزن."
    )


def limitless_keyboard(days: int, users: int = 1) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("➕ افزایش", callback_data="lim:d+"),
            InlineKeyboardButton(f"🕒 {days} روز", callback_data="lim:noop"),
            InlineKeyboardButton("➖ کاهش", callback_data="lim:d-"),
        ],
        [
            InlineKeyboardButton("➕ افزایش", callback_data="lim:u+"),
            InlineKeyboardButton(f"👥 {users} کاربر", callback_data="lim:noop"),
            InlineKeyboardButton("➖ کاهش", callback_data="lim:u-"),
        ],
        [InlineKeyboardButton("✅ تایید", callback_data="lim:ok")],
        [InlineKeyboardButton("◀️ همه‌ی دسته‌ها", callback_data="cat:back")],
        _home_row(),
    ])


PLAN_CATEGORIES: list[tuple[str, str, str]] = [
    ("limitless", "♾ Limitless · تک یا مولتی لوکیشن", "حجم بالا برای یک کاربر، با انتخاب تک لوکیشن یا مولتی لوکیشن."),
    ("premium", "💎 Premium · مولتی لوکیشن", "چند کشور در دسترس است و می‌تونی کشور مورد نیازت رو انتخاب کنی. مناسب بازی، هوش مصنوعی و کسانی که کشور متفاوت لازم دارن."),
    ("lite", "⚡ Lite · تک لوکیشن", "فقط یک کشور (آلمان) در دسترس است. اقتصادی‌ترین گزینه، مناسب پیام‌رسان، مرور و تماشای ویدیو."),
]
PLAN_CATEGORY_KEYS = {k for k, _, _ in PLAN_CATEGORIES}
# ویژگی‌های هر دسته (هر خط یک تیک). متن‌ها رو اینجا عوض کن.
PLAN_CATEGORY_FEATURES: dict[str, list[str]] = {
    "limitless": ["حجم بالا برای مصرف سنگین", "مناسب بازی، دانلود و کار روزانه", "تک لوکیشن یا مولتی لوکیشن"],
    "premium": ["مولتی لوکیشن (چند کشور)", "مناسب بازی و هوش مصنوعی", "انتخاب لوکیشن‌های متنوع"],
    "lite": ["تک لوکیشن (آلمان)", "مناسب پیام‌رسان، مرور و تماشای ویدیو"],
}


def _category_block(key: str, title: str, desc: str) -> str:
    feats = PLAN_CATEGORY_FEATURES.get(key, [])
    if key == "lite" and LITE_TURKEY_ENABLED:
        desc = "دو تک‌لوکیشن در دسترس است: آلمان یا ترکیه. اقتصادی‌ترین گزینه، مناسب پیام‌رسان، مرور و تماشای ویدیو."
        feats = ["تک لوکیشن (آلمان یا ترکیه)", "مناسب پیام‌رسان، مرور و تماشای ویدیو"]
    lines = [f"<b>{_esc(title)}</b>", f"<i>{_esc(desc)}</i>"]
    lines += [f"{ce('check', '✔️')} {_esc(f)}" for f in feats]
    return "\n".join(lines)


def categories_menu_text() -> str:
    blocks = [_category_block(k, t, d) for k, t, d, _count in categories_with_plans()]
    return (
        f"🛒 <b>خرید سرویس</b>\n"
        f"{SEP}\n"
        "هر دسته امکانات خودش رو داره؛ مقایسه کن و انتخاب کن.\n\n"
        + "\n\n".join(blocks)
        + f"\n{SEP}\n👇 یکی از دسته‌ها رو انتخاب کن"
    )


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
        # دسته‌هایی که کیپد قیمت اختصاصی دارند (Premium و Lite) حتی بدون پلن نشان داده می‌شوند
        if count or key in CATEGORY_GB_PRICES or key == "limitless":
            out.append((key, title, desc, count))
    return out


def categories_inline_keyboard() -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for key, title, _desc, count in categories_with_plans():
        if key == "limitless" and not count:
            label = f"{title}  ·  از {LIMITLESS_PRICE_30D:,} تومان"
        elif count:
            label = f"{title} ({count} پلن)"
        else:
            label = f"{title}  ·  هر گیگ {category_gb_price(key):,} تومان"
        rows.append([InlineKeyboardButton(label, callback_data=f"cat:{key}")])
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


async def show_lite_location_picker(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.callback_query.message if update.callback_query else update.message
    if not msg:
        return
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(LOCATION_LABELS["de"], callback_data="liloc:de")],
        [InlineKeyboardButton(LOCATION_LABELS["tr"], callback_data="liloc:tr")],
        _home_row(),
    ])
    await msg.reply_text(
        "⚡ <b>Lite · تک لوکیشن</b>\nلوکیشن موردنظرت رو انتخاب کن 👇",
        reply_markup=kb,
        parse_mode=ParseMode.HTML,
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
    base_svc = str(svc).split(":", 1)[0]
    context.user_data["gb_svc"] = svc if base_svc in SERVICE_LABELS else "vpn"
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
                 f"{SEP}\n"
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
        f"🏦 موجودی فعلی: <b>{bal:,} تومان</b>\n\n"
        "برای شارژ، یکی از مبالغ زیر رو انتخاب کن یا مبلغ دلخواهت رو بفرست 👇"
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
    lines = ["📱 <b>سرویس‌های من</b>", SEP, f"🔢 تعداد سرویس‌های فعال: <b>{len(services)}</b>", ""]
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
        f"👥 کاربر: <b>{_format_user_limit(plan_data.get('category', ''))}</b>\n"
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
            await update.callback_query.message.reply_text("⚠️ این پلن فعلاً در دسترس نیست. از منوی خرید گزینه‌ی دیگری انتخاب کن.")
        return
    await _send_order_summary(update, context, user.id, plan, mode=mode, target_uid=target_uid)


async def begin_custom_gb_order(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    gb_amount: int,
    mode: str = "new",
    target_uid: str = "",
    svc: str = "vpn",
    location: str = "",
) -> None:
    user = update.effective_user
    if not user:
        return
    if gb_amount <= 0:
        if update.callback_query and update.callback_query.message:
            await update.callback_query.message.reply_text("⚠️ اول حجم رو با دکمه‌های عددی وارد کن.")
        return
    loc_suffix = f" ({LOCATION_LABELS[location]})" if location in LOCATION_LABELS else ""
    custom_plan = {
        "id": 0,
        "name": f"سرویس حجمی {gb_amount:,} گیگ{loc_suffix}",
        "days": 0,
        "gb": gb_amount,
        "price": gb_amount * price_per_gb(svc),
        "location": location,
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
            await msg.reply_text("⚠️ سفارش پیدا نشد. لطفاً دوباره از منوی خرید شروع کن.")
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
            await msg.reply_text("⚠️ مبلغ رو به صورت عدد مثبت و به تومان بفرست.\nبرای انصراف /cancel بزن.")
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
            f"☎️ <b>پشتیبانی</b>\n{SEP}\n"
            f"هر سوالی داشتی، به این آیدی پیام بده:\n<b>{_esc(SUPPORT_USERNAME)}</b>\n"
            "<i>معمولاً در کمترین زمان پاسخ داده می‌شود.</i>",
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
    welcome = (
        f"✨ <b>سلام {_esc(_user_display_name(user))}!</b>\n"
        "خوش اومدی به <b>Mahi Cloud</b> 🌊\n\n"
        "🛒 خرید  ·  🔄 تمدید  ·  📱 سرویس‌ها\n"
        "💰 کیف پول  ·  🎁 اشتراک رایگان\n\n"
        "چی می‌خوای امروز؟ 👇"
    )
    sent_photo = False
    try:
        anim = io.BytesIO(base64.b64decode(WELCOME_GIF_B64))
        anim.name = "welcome.gif"
        await update.message.reply_animation(
            animation=anim,
            caption=welcome,
            reply_markup=main_reply_keyboard(update),
            parse_mode=ParseMode.HTML,
        )
        sent_photo = True
    except Exception as exc:  # noqa: BLE001
        log.warning("welcome animation failed: %s", exc)
    if not sent_photo:
        await update.message.reply_text(
            welcome,
            reply_markup=main_reply_keyboard(update),
            parse_mode=ParseMode.HTML,
        )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message or (update.callback_query.message if update.callback_query else None)
    if not msg:
        return
    txt = (
        "📖 <b>راهنمای سریع</b>\n"
        f"{SEP}\n"
        f"🛒 <b>خرید:</b> حجم دلخواه (هر گیگ {PRICE_PER_GB:,} تومان، زمان و کاربر نامحدود) یا پلن آماده.\n"
        "💰 <b>پرداخت:</b> از موجودی کیف پول، یا کارت‌به‌کارت با ارسال عکس رسید.\n"
        "🆓 <b>اشتراک رایگان:</b> تست رایگان، تاس و دعوت دوستان.\n"
        "✖️ <b>لغو:</b> هر عملیات جاری با /cancel.\n"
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
        await update.message.reply_text("↩️ عملیات لغو شد. هر وقت خواستی از منوی پایین ادامه بده.", reply_markup=main_reply_keyboard(update))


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



# ---------- هشدار استفاده‌ی بیش از حد از سرویس نامحدود ----------
# سقف اتصال همزمان برای سرویس‌های Limitless (طبق پلن: ۱ کاربر)
LIMITLESS_MAX_CONNECTIONS = 1
USAGE_WARN_TEXT = (
    "⚠️ <b>هشدار استفاده</b>\n\n"
    "سرویس نامحدود شما برای <b>{limit} کاربر</b> است و اتصال همزمان بیش از {limit} دستگاه ثبت شده.\n"
    "لطفاً فقط با همان تعداد کاربر استفاده کنید.\n\n"
    "اگه در این مورد سؤال داری، با پشتیبانی در ارتباط باشید."
)
USAGE_LIMIT_TEXT = (
    "🔒 <b>سرور شما قفل شد</b>\n\n"
    "به‌دلیل استفاده‌ی بیش از حد از سرویس نامحدود (بیش از {limit} کاربر خریداری‌شده) و تکرار هشدار، "
    "سرویس شما محدود شده است.\n\n"
    "برای بررسی و باز شدن دوباره‌ی سرور، با پشتیبانی در ارتباط باشید."
)


def _usage_strike_key(user_id: int, panel_uid: str) -> str:
    return f"usage_strike:{user_id}:{panel_uid}"


def limitless_user_limit(panel_uid: str) -> int:
    """تعداد کاربر خریداری‌شده برای یک سرویس Limitless را از سفارش می‌خواند.
    اگر پیدا نشد، سقف پیش‌فرض (۱ کاربر) برمی‌گردد."""
    row = None
    try:
        with _DB_LOCK:
            conn = _connect()
            try:
                row = conn.execute(
                    "SELECT plan_name FROM orders WHERE panel_uid = ? AND plan_name LIKE 'Limitless%' "
                    "ORDER BY id DESC LIMIT 1",
                    (panel_uid,),
                ).fetchone()
            finally:
                conn.close()
    except sqlite3.Error as exc:
        log.warning("limitless_user_limit db error: %s", exc)
    if not row:
        return LIMITLESS_MAX_CONNECTIONS
    m = re.search(r"Limitless\s+(\d+)\s+کاربر", str(row["plan_name"]))
    if not m:
        return LIMITLESS_MAX_CONNECTIONS
    return max(1, int(m.group(1)))


async def apply_usage_warning(
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    panel_uid: str,
    connections: int,
) -> str:
    """
    اگر تعداد اتصال‌ها از سقف بیشتر باشد، اخطار می‌دهد.
    بار اول: پیام هشدار به کاربر.
    بار دوم به بعد: پیام محدودیت به کاربر و اطلاع به ادمین‌ها.
    خروجی: "ok" | "warned" | "limited"
    خود بستن سرویس در پنل انجام نمی‌شود؛ تا وقتی API پنل تأیید نشده، ادمین باید دستی اقدام کند.
    """
    limit = limitless_user_limit(panel_uid)
    if connections <= limit:
        return "ok"
    key = _usage_strike_key(user_id, panel_uid)
    try:
        strikes = int(get_setting(key, "0") or "0") + 1
    except ValueError:
        strikes = 1
    set_setting(key, str(strikes))

    if strikes == 1:
        text, result = USAGE_WARN_TEXT.format(limit=limit), "warned"
    else:
        text, result = USAGE_LIMIT_TEXT.format(limit=limit), "limited"
        support_targets = [SUPPORT_CHAT_ID] if SUPPORT_CHAT_ID else list(ADMIN_IDS)
        support_text = (
            f"🔒 سرور کاربر {user_id} (شناسه‌ی سرویس: {panel_uid}، خریداری‌شده: {limit} کاربر) "
            f"به‌دلیل استفاده‌ی بیش از حد ({connections} اتصال، هشدار بار {strikes}) قفل شد.\n"
            "سرور را از پنل قفل کن. وقتی کاربر به پشتیبانی پیام داد و موضوع حل شد، "
            "دکمه‌ی زیر را بزن تا سرور دوباره در دسترس کاربر قرار بگیرد."
        )
        unlock_kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("🔓 باز کردن قفل", callback_data=f"ulk:{user_id}:{panel_uid}")]]
        )
        for target in support_targets:
            try:
                await context.bot.send_message(chat_id=target, text=support_text, reply_markup=unlock_kb)
            except TelegramError as exc:
                log.warning("usage support notify failed: %s", exc)
    try:
        await context.bot.send_message(chat_id=user_id, text=text, parse_mode=ParseMode.HTML)
    except TelegramError as exc:
        log.warning("usage warning send failed for %s: %s", user_id, exc)
    return result


async def usage_warn_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/usagewarn <user_id> <panel_uid> <تعداد اتصال>  (فقط ادمین)"""
    user = update.effective_user
    if not user or not update.message:
        return
    if not is_admin(user.id):
        await update.message.reply_text("این دستور مخصوص مدیران ربات است.")
        return
    args = context.args or []
    if len(args) != 3 or not args[0].isdigit() or not args[2].isdigit():
        await update.message.reply_text(
            "فرمت: /usagewarn آیدی_کاربر شناسه_سرویس تعداد_اتصال\n"
            "مثال: /usagewarn 123456 abc123 2"
        )
        return
    result = await apply_usage_warning(context, int(args[0]), args[1], int(args[2]))
    labels = {
        "ok": "تعداد اتصال در حد مجاز بود؛ هشداری ارسال نشد.",
        "warned": "✅ هشدار اول ارسال شد.",
        "limited": "🚫 هشدار تکراری بود؛ پیام محدودیت ارسال شد و ادمین‌ها مطلع شدند.",
    }
    await update.message.reply_text(labels.get(result, result))


async def _usage_unlock(context: ContextTypes.DEFAULT_TYPE, target_uid: int, panel_uid: str) -> str:
    """شمارنده را صفر و به کاربر خبر می‌دهد. خروجی: متن نتیجه برای ادمین."""
    set_setting(_usage_strike_key(target_uid, panel_uid), "0")
    try:
        await context.bot.send_message(
            chat_id=target_uid,
            text=(
                "✅ <b>سرور شما دوباره در دسترس قرار گرفت</b>\n\n"
                "لطفاً فقط با تعداد کاربری که خریده‌اید استفاده کنید. "
                "اگه سؤالی داری، با پشتیبانی در ارتباط باشید."
            ),
            parse_mode=ParseMode.HTML,
        )
        return "✅ شمارنده صفر شد و پیام به کاربر ارسال شد. سرور را هم در پنل باز کن."
    except TelegramError as exc:
        log.warning("usage unlock notify failed: %s", exc)
        return "⚠️ شمارنده صفر شد ولی ارسال پیام به کاربر ناموفق بود. سرور را هم در پنل باز کن."


async def usage_restore_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/usagerestore <user_id> <panel_uid>  (فقط ادمین): شمارنده‌ی اخطار را صفر و به کاربر خبر می‌دهد."""
    user = update.effective_user
    if not user or not update.message:
        return
    if not is_admin(user.id):
        await update.message.reply_text("این دستور مخصوص مدیران ربات است.")
        return
    args = context.args or []
    if len(args) != 2 or not args[0].isdigit():
        await update.message.reply_text("فرمت: /usagerestore آیدی_کاربر شناسه_سرویس")
        return
    result = await _usage_unlock(context, int(args[0]), args[1])
    await update.message.reply_text(result)


async def gbprice_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/gbprice  → نمایش قیمت‌ها
    /gbprice lite 6000  → تغییر قیمت هر گیگ
    /gbprice lite reset → برگشت به قیمت پیش‌فرض  (فقط ادمین)"""
    user = update.effective_user
    if not user or not update.message:
        return
    if not is_admin(user.id):
        await update.message.reply_text("این دستور مخصوص مدیران ربات است.")
        return
    args = [a.strip().lower() for a in (context.args or [])]
    if not args:
        lines = ["💲 <b>قیمت هر گیگ دسته‌ها</b>"]
        for key in CATEGORY_GB_PRICES:
            lines.append(f"• {key}: <b>{category_gb_price(key):,}</b> تومان")
        lines.append("\nتغییر: <code>/gbprice lite 6000</code>")
        lines.append("برگشت: <code>/gbprice lite reset</code>")
        await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)
        return
    if len(args) != 2 or args[0] not in CATEGORY_GB_PRICES:
        keys = " | ".join(CATEGORY_GB_PRICES)
        await update.message.reply_text(f"فرمت: /gbprice دسته قیمت\nدسته‌ها: {keys}")
        return
    cat, value = args
    if value == "reset":
        set_setting(f"gb_price:{cat}", "")
        await update.message.reply_text(f"✅ قیمت {cat} به پیش‌فرض ({CATEGORY_GB_PRICES[cat]:,} تومان) برگشت.")
        return
    if not value.isdigit() or int(value) <= 0:
        await update.message.reply_text("قیمت باید عدد مثبت به تومان باشه. مثال: /gbprice lite 6000")
        return
    set_setting(f"gb_price:{cat}", str(int(value)))
    await update.message.reply_text(f"✅ قیمت هر گیگ {cat} شد: {int(value):,} تومان")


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

    if data.startswith("ulk:"):
        if not is_admin(q.from_user.id):
            return
        parts = data.split(":", 2)
        if len(parts) == 3 and parts[1].isdigit():
            result = await _usage_unlock(context, int(parts[1]), parts[2])
            try:
                await q.edit_message_text(f"{q.message.text_html or q.message.text}\n\n{result}", parse_mode=ParseMode.HTML)
            except TelegramError:
                await q.message.reply_text(result)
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
        loc = ""
        if LITE_TURKEY_ENABLED and svc == "vpn:lite":
            loc = str(context.user_data.get("lite_loc") or "de")
        await begin_custom_gb_order(update, context, gb_val, mode=mode, target_uid=target_uid, svc=svc, location=loc)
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

    if data.startswith("lim:"):
        action = data.split(":", 1)[1]
        if action == "noop":
            return
        days = _limitless_days(context)
        users = _limitless_users(context)
        if action == "d+":
            days = min(LIMITLESS_MAX_DAYS, days + LIMITLESS_STEP_DAYS)
        elif action == "d-":
            days = max(LIMITLESS_STEP_DAYS, days - LIMITLESS_STEP_DAYS)
        elif action == "u+":
            users = min(LIMITLESS_MAX_USERS, users + 1)
        elif action == "u-":
            users = max(1, users - 1)
        elif action == "ok":
            custom_plan = {
                "id": 0,
                "name": f"Limitless {users} کاربر {days} روزه",
                "days": days,
                "gb": 0,
                "price": _limitless_price(days, users),
            }
            await _send_order_summary(update, context, user_id, custom_plan, mode="new", target_uid="", svc="vpn")
            return
        context.user_data["lim_days"] = days
        context.user_data["lim_users"] = users
        try:
            await q.edit_message_text(limitless_text(days, users), reply_markup=limitless_keyboard(days, users), parse_mode=ParseMode.HTML)
        except TelegramError:
            pass
        return

    if data.startswith("liloc:"):
        loc = data.split(":", 1)[1]
        if LITE_TURKEY_ENABLED and loc in LOCATION_LABELS:
            context.user_data["lite_loc"] = loc
            await open_custom_gb_keypad(update, context, mode="new", svc="vpn:lite")
        return

    if data.startswith("cat:"):
        key = data.split(":", 1)[1]
        if key not in PLAN_CATEGORY_KEYS:
            return
        if key == "lite" and LITE_TURKEY_ENABLED:
            await show_lite_location_picker(update, context)
            return
        if key in CATEGORY_GB_PRICES:
            await open_custom_gb_keypad(update, context, mode="new", svc=f"vpn:{key}")
            return
        if key == "limitless":
            days = LIMITLESS_STEP_DAYS
            users = 1
            context.user_data["lim_days"] = days
            context.user_data["lim_users"] = users
            await q.message.reply_text(limitless_text(days, users), reply_markup=limitless_keyboard(days, users), parse_mode=ParseMode.HTML)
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

    if data.startswith("cpl:"):
        puid = data.split(":", 1)[1].strip()
        link = get_service_link(user_id, puid) if puid else ""
        if link:
            await q.message.reply_text(
                "📋 لینک اتصال (برای کپی، روی متن بزن):\n<code>" + _esc(link) + "</code>",
                parse_mode=ParseMode.HTML,
            )
        else:
            await q.message.reply_text("❌ لینک این سرویس پیدا نشد. با پشتیبانی هماهنگ کن.")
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
    app.add_handler(CommandHandler("usagewarn", usage_warn_cmd))
    app.add_handler(CommandHandler("usagerestore", usage_restore_cmd))
    app.add_handler(CommandHandler("maintenance", maintenance_cmd))
    app.add_handler(CommandHandler("backup", backup_cmd))
    app.add_handler(CommandHandler("stickeroff", stickeroff_cmd))
    app.add_handler(CommandHandler("admin", lambda u, c: show_admin_panel(u, c)))
    app.add_handler(MessageHandler(filters.Sticker.ALL, sticker_capture))
    app.add_handler(CommandHandler("discount", discount_cmd))
    app.add_handler(CommandHandler("plancat", plancat_cmd))
    app.add_handler(CommandHandler("gbprice", gbprice_cmd))
    app.add_handler(CommandHandler("plannew", plannew_cmd))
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
