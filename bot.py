
import os
import logging
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

from telegram import (
    Update,
    ReplyKeyboardMarkup,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    CopyTextButton,
)
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

# ==================================================
# CONFIG
# ==================================================

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

logger = logging.getLogger(__name__)

TOKEN = (
    os.getenv("TELEGRAM_BOT_TOKEN")
    or os.getenv("BOT_TOKEN")
    or ""
).strip()

ADMIN_ID_RAW = os.getenv("ADMIN_ID", "").strip()

try:
    ADMIN_ID = int(ADMIN_ID_RAW) if ADMIN_ID_RAW else None
except ValueError:
    ADMIN_ID = None

DB_PATH = os.getenv("DB_PATH", "bot_data.sqlite3")

# Dummy values for testing only
DEMO_CARD = "0000-0000-0000-0000"
DEMO_RIAL = "100000"
DEMO_TOMAN = "10000"

MENU_REQUEST = "📝 ثبت درخواست آزمایشی"
MENU_PROFILE = "👤 پروفایل"
MENU_INFO = "📋 اطلاعات نمونه"
MENU_SUPPORT = "💬 پشتیبانی"
MENU_HOME = "🏠 منوی اصلی"

MENU_OPTIONS = {
    MENU_REQUEST,
    MENU_PROFILE,
    MENU_INFO,
    MENU_SUPPORT,
    MENU_HOME,
}

MAIN_MENU = ReplyKeyboardMarkup(
    [
        [MENU_REQUEST, MENU_PROFILE],
        [MENU_INFO, MENU_SUPPORT],
        [MENU_HOME],
    ],
    resize_keyboard=True,
)


# ==================================================
# DATABASE
# ==================================================

@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row

    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def now_text():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT,
                created_at TEXT NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                description TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                reviewed_at TEXT
            )
        """)


def is_admin(user_id):
    return ADMIN_ID is not None and user_id == ADMIN_ID


def register_user(user):
    with db() as conn:
        conn.execute(
            """
            INSERT INTO users
            (user_id, username, full_name, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username=excluded.username,
                full_name=excluded.full_name
            """,
            (
                user.id,
                user.username or "",
                user.full_name or "",
                now_text(),
            ),
        )


# ==================================================
# START
# ==================================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user

    if not user or not update.message:
        return

    context.user_data.pop("state", None)

    try:
        register_user(user)
    except sqlite3.Error:
        logger.exception("User registration failed")
        await update.message.reply_text(
            "خطا در ذخیره اطلاعات کاربر رخ داد."
        )
        return

    await update.message.reply_text(
        "به ربات آزمایشی خوش آمدی.\n"
        "از منوی زیر یک گزینه انتخاب کن.",
        reply_markup=MAIN_MENU,
    )


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("state", None)

    if update.message:
        await update.message.reply_text(
            "عملیات لغو شد.",
            reply_markup=MAIN_MENU,
        )


# ==================================================
# PROFILE
# ==================================================

async def show_profile(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    user = update.effective_user

    with db() as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM requests WHERE user_id=?",
            (user.id,),
        ).fetchone()[0]

    await update.message.reply_text(
        "👤 پروفایل\n\n"
        f"نام: {user.full_name}\n"
        f"شناسه کاربری: {user.id}\n"
        f"تعداد درخواست‌ها: {count}",
        reply_markup=MAIN_MENU,
    )


# ==================================================
# DEMO INFO AND COPY BUTTONS
# ==================================================

async def show_demo_info(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "📋 کپی شماره نمونه",
                copy_text=CopyTextButton(DEMO_CARD),
            )
        ],
        [
            InlineKeyboardButton(
                "📋 کپی مبلغ ریالی نمونه",
                copy_text=CopyTextButton(DEMO_RIAL),
            )
        ],
        [
            InlineKeyboardButton(
                "📋 کپی مبلغ تومانی نمونه",
                copy_text=CopyTextButton(DEMO_TOMAN),
            )
        ],
    ])

    await update.message.reply_text(
        "📋 اطلاعات نمایشی و ساختگی\n\n"
        f"شماره نمونه: {DEMO_CARD}\n"
        f"مبلغ به ریال: {DEMO_RIAL}\n"
        f"مبلغ به تومان: {DEMO_TOMAN}\n\n"
        "این مقادیر فقط برای تست هستند.",
        reply_markup=keyboard,
    )


# ==================================================
# REQUEST
# ==================================================

async def begin_request(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    context.user_data["state"] = "request"

    await update.message.reply_text(
        "شرح درخواست آزمایشی خود را در یک پیام بفرست.\n"
        "برای لغو دستور /cancel را ارسال کن."
    )


async def save_request(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    description: str,
):
    user = update.effective_user

    with db() as conn:
        cursor = conn.execute(
            """
            INSERT INTO requests
            (user_id, description, status, created_at)
            VALUES (?, ?, 'pending', ?)
            """,
            (user.id, description[:3000], now_text()),
        )

        request_id = cursor.lastrowid

    await update.message.reply_text(
        f"✅ درخواست آزمایشی ثبت شد.\n"
        f"شماره درخواست: {request_id}",
        reply_markup=MAIN_MENU,
    )

    if not ADMIN_ID:
        await update.message.reply_text(
            "شناسه مدیر تنظیم نشده است؛ اعلان ارسال نشد."
        )
        return

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "✅ تأیید درخواست",
                callback_data=f"approve:{request_id}",
            ),
            InlineKeyboardButton(
                "❌ رد درخواست",
                callback_data=f"reject:{request_id}",
            ),
        ]
    ])

    admin_message = (
        f"📝 درخواست آزمایشی شماره {request_id}\n\n"
        f"نام کاربر: {user.full_name}\n"
        f"شناسه کاربر: {user.id}\n"
        f"نام کاربری: @{user.username or 'ندارد'}\n\n"
        f"متن درخواست:\n{description[:3000]}"
    )

    try:
        await context.bot.send_message(
            chat_id=ADMIN_ID,
            text=admin_message,
            reply_markup=keyboard,
        )
    except Exception:
        logger.exception("Request notification failed")
        await update.message.reply_text(
            "درخواست ذخیره شد، اما ارسال اعلان به مدیر ناموفق بود."
        )


# ==================================================
# SUPPORT
# ==================================================

async def begin_support(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    context.user_data["state"] = "support"

    await update.message.reply_text(
        "پیام خود را برای پشتیبانی بفرست.\n"
        "برای لغو دستور /cancel را ارسال کن."
    )


async def send_support_message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    message_text: str,
):
    user = update.effective_user

    await update.message.reply_text(
        "✅ پیام شما ثبت شد.",
        reply_markup=MAIN_MENU,
    )

    if not ADMIN_ID:
        await update.message.reply_text(
            "شناسه مدیر تنظیم نشده است."
        )
        return

    admin_message = (
        "💬 پیام جدید پشتیبانی\n\n"
        f"نام: {user.full_name}\n"
        f"شناسه: {user.id}\n\n"
        f"متن پیام:\n{message_text[:3000]}\n\n"
        f"پاسخ به کاربر:\n/reply {user.id} متن پاسخ"
    )

    try:
        await context.bot.send_message(
            chat_id=ADMIN_ID,
            text=admin_message,
        )
    except Exception:
        logger.exception("Support forwarding failed")
        await update.message.reply_text(
            "ارسال پیام به مدیر ناموفق بود."
        )


# ==================================================
# TEXT HANDLER
# ==================================================

async def handle_text(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    if not update.message or not update.effective_user:
        return

    text = (update.message.text or "").strip()

    if not text:
        return

    # Menu choices cancel previous waiting state.
    if text in MENU_OPTIONS:
        context.user_data.pop("state", None)

        if text == MENU_HOME:
            await update.message.reply_text(
                "🏠 منوی اصلی",
                reply_markup=MAIN_MENU,
            )
            return

        if text == MENU_REQUEST:
            await begin_request(update, context)
            return

        if text == MENU_PROFILE:
            await show_profile(update, context)
            return

        if text == MENU_INFO:
            await show_demo_info(update, context)
            return

        if text == MENU_SUPPORT:
            await begin_support(update, context)
            return

    state = context.user_data.get("state")

    if state == "request":
        context.user_data.pop("state", None)
        await save_request(update, context, text)
        return

    if state == "support":
        context.user_data.pop("state", None)
        await send_support_message(update, context, text)
        return

    await update.message.reply_text(
        "لطفاً از منوی اصلی یک گزینه انتخاب کن.",
        reply_markup=MAIN_MENU,
    )


# ==================================================
# ADMIN APPROVE / REJECT
# ==================================================

async def admin_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    query = update.callback_query

    if not query:
        return

    if not is_admin(query.from_user.id):
        await query.answer(
            "دسترسی ندارید.",
            show_alert=True,
        )
        return

    try:
        action, request_id_text = query.data.split(":", 1)
        request_id = int(request_id_text)
    except (ValueError, AttributeError):
        await query.answer(
            "درخواست نامعتبر است.",
            show_alert=True,
        )
        return

    if action == "approve":
        new_status = "approved"
    elif action == "reject":
        new_status = "rejected"
    else:
        await query.answer(
            "عملیات نامعتبر است.",
            show_alert=True,
        )
        return

    with db() as conn:
        cursor = conn.execute(
            """
            UPDATE requests
            SET status=?, reviewed_at=?
            WHERE id=? AND status='pending'
            """,
            (new_status, now_text(), request_id),
        )

        changed = cursor.rowcount

        if changed != 1:
            row = conn.execute(
                "SELECT id FROM requests WHERE id=?",
                (request_id,),
            ).fetchone()

            if row is None:
                message = "درخواست پیدا نشد."
            else:
                message = "این درخواست قبلاً بررسی شده است."

            await query.answer(
                message,
                show_alert=True,
            )
            return

        row = conn.execute(
            "SELECT user_id FROM requests WHERE id=?",
            (request_id,),
        ).fetchone()

        target_user = row["user_id"]

    await query.answer("عملیات ثبت شد.")

    if new_status == "approved":
        admin_message = (
            f"✅ درخواست آزمایشی {request_id} تأیید شد."
        )
        user_message = (
            "✅ از طرف پشتیبانی تأیید شد.\n\n"
            "این پیام فقط به معنی تأیید درخواست آزمایشی است."
        )
    else:
        admin_message = (
            f"❌ درخواست آزمایشی {request_id} رد شد."
        )
        user_message = (
            "❌ درخواست آزمایشی شما توسط پشتیبانی رد شد."
        )

    await query.edit_message_text(admin_message)

    try:
        await context.bot.send_message(
            chat_id=target_user,
            text=user_message,
        )
    except Exception:
        logger.exception("User notification failed")


# ==================================================
# ADMIN PANEL
# ==================================================

async def admin_panel(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ دسترسی ندارید.")
        return

    with db() as conn:
        users = conn.execute(
            "SELECT COUNT(*) FROM users"
        ).fetchone()[0]

        total = conn.execute(
            "SELECT COUNT(*) FROM requests"
        ).fetchone()[0]

        pending = conn.execute(
            "SELECT COUNT(*) FROM requests WHERE status='pending'"
        ).fetchone()[0]

        approved = conn.execute(
            "SELECT COUNT(*) FROM requests WHERE status='approved'"
        ).fetchone()[0]

        rejected = conn.execute(
            "SELECT COUNT(*) FROM requests WHERE status='rejected'"
        ).fetchone()[0]

    await update.message.reply_text(
        "⚙️ پنل مدیریت\n\n"
        f"👥 کاربران: {users}\n"
        f"📋 کل درخواست‌ها: {total}\n"
        f"🕓 در انتظار: {pending}\n"
        f"✅ تأیید شده: {approved}\n"
        f"❌ رد شده: {rejected}"
    )


# ==================================================
# ADMIN REPLY
# ==================================================

async def reply_to_user(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ دسترسی ندارید.")
        return

    parts = (update.message.text or "").split(maxsplit=2)

    if len(parts) < 3 or not parts[1].isdigit():
        await update.message.reply_text(
            "فرمت صحیح:\n"
            "/reply شناسه_کاربر متن پاسخ"
        )
        return

    user_id = int(parts[1])
    reply_text = parts[2]

    try:
        await context.bot.send_message(
            chat_id=user_id,
            text=f"💬 پاسخ پشتیبانی:\n\n{reply_text}",
        )

        await update.message.reply_text("✅ پاسخ ارسال شد.")

    except Exception:
        logger.exception("Admin reply failed")
        await update.message.reply_text(
            "❌ ارسال پاسخ انجام نشد."
        )


# ==================================================
# ERROR HANDLER
# ==================================================

async def error_handler(
    update: object,
    context: ContextTypes.DEFAULT_TYPE,
):
    logger.error(
        "Unhandled exception",
        exc_info=context.error,
    )


# ==================================================
# MAIN
# ==================================================

def main():
    if not TOKEN:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN در تنظیمات هاست وجود ندارد."
        )

    if ADMIN_ID is None:
        logger.warning(
            "ADMIN_ID تنظیم نشده است؛ امکانات مدیر غیرفعال هستند."
        )

    init_db()

    app = Application.builder().token(TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CommandHandler("admin", admin_panel))
    app.add_handler(CommandHandler("reply", reply_to_user))

    app.add_handler(
        CallbackQueryHandler(
            admin_callback,
            pattern=r"^(approve|reject):\d+$",
        )
    )

    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            handle_text,
        )
    )

    app.add_error_handler(error_handler)

    logger.info("Bot is starting")

    app.run_polling()


if __name__ == "__main__":
    main()
            
