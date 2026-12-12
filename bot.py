
import os
import re
import time
import asyncio
import logging
import sqlite3

from datetime import datetime, timezone
from contextlib import contextmanager

from telegram import (
    Update,
    ReplyKeyboardMarkup,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from telegram.error import (
    TelegramError,
    RetryAfter,
    Forbidden,
)
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

# =====================================================
# CONFIGURATION
# =====================================================

BOT_TOKEN = (
    os.getenv("TELEGRAM_BOT_TOKEN")
    or os.getenv("BOT_TOKEN")
)

ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
DB_PATH = os.getenv("DB_PATH", "mahi_bot.db")

if not BOT_TOKEN:
    raise RuntimeError("TELEGRAM_BOT_TOKEN تنظیم نشده است.")

if ADMIN_ID <= 0:
    raise RuntimeError("ADMIN_ID باید یک شناسه عددی معتبر باشد.")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)

logger = logging.getLogger("MahiCloudBot")

# =====================================================
# DATABASE
# =====================================================

@contextmanager
def database():
    con = sqlite3.connect(
        DB_PATH,
        timeout=30,
    )

    con.row_factory = sqlite3.Row

    try:
        con.execute("PRAGMA foreign_keys=ON")
        yield con
        con.commit()

    except Exception:
        con.rollback()
        raise

    finally:
        con.close()


def now():
    return datetime.now(timezone.utc).isoformat()


def init_db():
    with database() as con:

        con.execute("PRAGMA journal_mode=WAL")

        con.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                joined_at TEXT NOT NULL,
                blocked INTEGER NOT NULL DEFAULT 0
            )
        """)

        con.execute("""
            CREATE TABLE IF NOT EXISTS tickets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'open',
                created_at TEXT NOT NULL,
                closed_at TEXT,
                FOREIGN KEY(user_id)
                    REFERENCES users(user_id)
            )
        """)

        con.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticket_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                sender TEXT NOT NULL,
                message TEXT,
                file_id TEXT,
                file_type TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY(ticket_id)
                    REFERENCES tickets(id)
            )
        """)

        con.execute("""
            CREATE INDEX IF NOT EXISTS idx_ticket_user
            ON tickets(user_id, status)
        """)

        con.execute("""
            CREATE INDEX IF NOT EXISTS idx_message_ticket
            ON messages(ticket_id)
        """)


# =====================================================
# USER DATABASE FUNCTIONS
# =====================================================

def register_user(user):
    with database() as con:
        con.execute("""
            INSERT INTO users (
                user_id,
                username,
                first_name,
                joined_at
            )
            VALUES (?, ?, ?, ?)

            ON CONFLICT(user_id)
            DO UPDATE SET
                username=excluded.username,
                first_name=excluded.first_name
        """, (
            user.id,
            user.username or "",
            user.first_name or "",
            now(),
        ))


def get_user(user_id):
    with database() as con:
        return con.execute(
            "SELECT * FROM users WHERE user_id=?",
            (user_id,),
        ).fetchone()


def is_blocked(user_id):
    user = get_user(user_id)
    return bool(user and user["blocked"])


def set_blocked(user_id, blocked):
    with database() as con:
        return con.execute("""
            UPDATE users
            SET blocked=?
            WHERE user_id=?
        """, (
            int(blocked),
            user_id,
        )).rowcount


def get_all_users():
    with database() as con:
        return con.execute("""
            SELECT user_id
            FROM users
            WHERE blocked=0
            ORDER BY joined_at
        """).fetchall()


# =====================================================
# TICKET DATABASE FUNCTIONS
# =====================================================

def create_ticket(user_id):
    with database() as con:
        cursor = con.execute("""
            INSERT INTO tickets (
                user_id,
                status,
                created_at
            )
            VALUES (?, 'open', ?)
        """, (
            user_id,
            now(),
        ))

        return cursor.lastrowid


def get_open_ticket(user_id):
    with database() as con:
        return con.execute("""
            SELECT *
            FROM tickets
            WHERE user_id=?
            AND status='open'
            ORDER BY id DESC
            LIMIT 1
        """, (user_id,)).fetchone()


def get_ticket(ticket_id):
    with database() as con:
        return con.execute(
            "SELECT * FROM tickets WHERE id=?",
            (ticket_id,),
        ).fetchone()


def close_ticket(ticket_id):
    with database() as con:
        cursor = con.execute("""
            UPDATE tickets
            SET status='closed',
                closed_at=?
            WHERE id=?
            AND status='open'
        """, (
            now(),
            ticket_id,
        ))

        return cursor.rowcount > 0


def save_message(
    ticket_id,
    user_id,
    sender,
    message=None,
    file_id=None,
    file_type=None,
):
    with database() as con:
        con.execute("""
            INSERT INTO messages (
                ticket_id,
                user_id,
                sender,
                message,
                file_id,
                file_type,
                created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (
            ticket_id,
            user_id,
            sender,
            message,
            file_id,
            file_type,
            now(),
        ))


def get_ticket_history(ticket_id):
    with database() as con:
        return con.execute("""
            SELECT *
            FROM messages
            WHERE ticket_id=?
            ORDER BY id ASC
        """, (ticket_id,)).fetchall()


def get_open_tickets():
    with database() as con:
        return con.execute("""
            SELECT
                tickets.*,
                users.username,
                users.first_name
            FROM tickets
            JOIN users
            ON tickets.user_id=users.user_id
            WHERE tickets.status='open'
            ORDER BY tickets.created_at DESC
            LIMIT 30
        """).fetchall()


# =====================================================
# STATISTICS
# =====================================================

def get_stats():
    with database() as con:

        total_users = con.execute(
            "SELECT COUNT(*) FROM users"
        ).fetchone()[0]

        active_users = con.execute(
            "SELECT COUNT(*) FROM users WHERE blocked=0"
        ).fetchone()[0]

        blocked_users = con.execute(
            "SELECT COUNT(*) FROM users WHERE blocked=1"
        ).fetchone()[0]

        open_tickets = con.execute(
            "SELECT COUNT(*) FROM tickets WHERE status='open'"
        ).fetchone()[0]

        closed_tickets = con.execute(
            "SELECT COUNT(*) FROM tickets WHERE status='closed'"
        ).fetchone()[0]

        return (
            total_users,
            active_users,
            blocked_users,
            open_tickets,
            closed_tickets,
        )


# =====================================================
# KEYBOARDS
# =====================================================

def main_keyboard():
    return ReplyKeyboardMarkup(
        [
            ["👤 حساب کاربری"],
            ["🆘 پشتیبانی", "📚 راهنما"],
            ["📞 ارتباط با ما"],
        ],
        resize_keyboard=True,
    )


def admin_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "📊 آمار",
                callback_data="stats",
            ),
            InlineKeyboardButton(
                "🎫 درخواست‌های باز",
                callback_data="tickets",
            ),
        ],
    ])


def ticket_keyboard(ticket_id):
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "🔒 بستن درخواست",
                callback_data=f"close:{ticket_id}",
            )
        ],
        [
            InlineKeyboardButton(
                "📜 تاریخچه درخواست",
                callback_data=f"history:{ticket_id}",
            )
        ],
    ])


# =====================================================
# UTILITIES
# =====================================================

def admin_only(user_id):
    return user_id == ADMIN_ID


def get_message_content(message):
    if message.text:
        return message.text, None, None

    if message.photo:
        return (
            message.caption or "تصویر ارسال شد",
            message.photo[-1].file_id,
            "photo",
        )

    if message.document:
        return (
            message.caption or "فایل ارسال شد",
            message.document.file_id,
            "document",
        )

    if message.video:
        return (
            message.caption or "ویدیو ارسال شد",
            message.video.file_id,
            "video",
        )

    if message.voice:
        return (
            "پیام صوتی ارسال شد",
            message.voice.file_id,
            "voice",
        )

    if message.audio:
        return (
            message.caption or "فایل صوتی ارسال شد",
            message.audio.file_id,
            "audio",
        )

    if message.animation:
        return (
            message.caption or "انیمیشن ارسال شد",
            message.animation.file_id,
            "animation",
        )

    return "نوع پیام پشتیبانی نمی‌شود", None, None


async def send_saved_file(
    bot,
    chat_id,
    file_id,
    file_type,
    caption=None,
):
    if not file_id:
        if caption:
            await bot.send_message(chat_id, caption)
        return

    if file_type == "photo":
        await bot.send_photo(
            chat_id,
            file_id,
            caption=caption,
        )

    elif file_type == "document":
        await bot.send_document(
            chat_id,
            file_id,
            caption=caption,
        )

    elif file_type == "video":
        await bot.send_video(
            chat_id,
            file_id,
            caption=caption,
        )

    elif file_type == "voice":
        await bot.send_voice(
            chat_id,
            file_id,
            caption=caption,
        )

    elif file_type == "audio":
        await bot.send_audio(
            chat_id,
            file_id,
            caption=caption,
        )

    elif file_type == "animation":
        await bot.send_animation(
            chat_id,
            file_id,
            caption=caption,
        )

    else:
        await bot.send_message(
            chat_id,
            caption or "پیام",
        )


# =====================================================
# START
# =====================================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user

    register_user(user)

    if is_blocked(user.id):
        await update.message.reply_text(
            "دسترسی حساب شما محدود شده است."
        )
        return

    await update.message.reply_text(
        f"سلام {user.first_name} 🌟\n\n"
        "به MahiCloud خوش آمدی.\n"
        "از منوی زیر استفاده کن.",
        reply_markup=main_keyboard(),
    )


# =====================================================
# PROFILE
# =====================================================

async def profile(update, context):
    user = update.effective_user
    data = get_user(user.id)

    if not data:
        register_user(user)
        data = get_user(user.id)

    username = (
        "@" + data["username"]
        if data["username"]
        else "ندارد"
    )

    await update.message.reply_text(
        "👤 حساب کاربری\n\n"
        f"شناسه: {user.id}\n"
        f"نام: {data['first_name']}\n"
        f"نام کاربری: {username}\n"
        f"تاریخ عضویت: {data['joined_at'][:10]}"
    )


# =====================================================
# SUPPORT
# =====================================================

async def support(update, context):
    user = update.effective_user

    if is_blocked(user.id):
        await update.message.reply_text(
            "دسترسی شما محدود شده است."
        )
        return

    context.user_data["support_mode"] = True

    await update.message.reply_text(
        "🆘 پشتیبانی\n\n"
        "پیام یا فایل خود را ارسال کن.\n"
        "برای لغو از /cancel استفاده کن."
    )


async def cancel(update, context):
    context.user_data["support_mode"] = False

    await update.message.reply_text(
        "عملیات لغو شد.",
        reply_markup=main_keyboard(),
    )


async def receive_support(
    update,
    context,
):
    user = update.effective_user
    message = update.message

    if is_blocked(user.id):
        await message.reply_text("دسترسی شما محدود شده است.")
        return

    if not context.user_data.get("support_mode"):
        return

    text, file_id, file_type = get_message_content(message)

    ticket = get_open_ticket(user.id)

    if not ticket:
        ticket_id = create_ticket(user.id)
    else:
        ticket_id = ticket["id"]

    save_message(
        ticket_id,
        user.id,
        "user",
        text,
        file_id,
        file_type,
    )

    try:
        await context.bot.send_message(
            ADMIN_ID,
            "📩 پیام جدید پشتیبانی\n\n"
            f"کاربر: {user.first_name}\n"
            f"شناسه: {user.id}\n"
            f"درخواست: #{ticket_id}\n"
            f"پیام: {text}",
            reply_markup=ticket_keyboard(ticket_id),
        )

        if file_id:
            await send_saved_file(
                context.bot,
                ADMIN_ID,
                file_id,
                file_type,
                f"📎 فایل کاربر {user.id}",
            )

        await message.reply_text(
            "✅ پیام شما ارسال شد.",
            reply_markup=main_keyboard(),
        )

        context.user_data["support_mode"] = False

    except TelegramError:
        logger.exception("Support forwarding failed")

        await message.reply_text(
            "ارسال پیام با مشکل روبه‌رو شد. دوباره تلاش کن."
        )


# =====================================================
# ADMIN PANEL
# =====================================================

async def admin(update, context):
    if not admin_only(update.effective_user.id):
        await update.message.reply_text("⛔ دسترسی ندارید.")
        return

    await update.message.reply_text(
        "⚙️ پنل مدیریت MahiCloud",
        reply_markup=admin_keyboard(),
    )


async def admin_callbacks(update, context):
    query = update.callback_query
    await query.answer()

    if not admin_only(query.from_user.id):
        await query.edit_message_text("⛔ دسترسی ندارید.")
        return

    if query.data == "stats":

        (
            total,
            active,
            blocked,
            opened,
            closed,
        ) = get_stats()

        await query.edit_message_text(
            "📊 آمار ربات\n\n"
            f"کل کاربران: {total}\n"
            f"فعال: {active}\n"
            f"مسدود: {blocked}\n"
            f"درخواست باز: {opened}\n"
            f"درخواست بسته: {closed}"
        )

    elif query.data == "tickets":

        tickets = get_open_tickets()

        if not tickets:
            await query.edit_message_text(
                "درخواست بازی وجود ندارد."
            )
            return

        for ticket in tickets:
            await context.bot.send_message(
                ADMIN_ID,
                f"🎫 درخواست #{ticket['id']}\n"
                f"کاربر: {ticket['first_name']}\n"
                f"شناسه: {ticket['user_id']}\n"
                f"وضعیت: {ticket['status']}",
                reply_markup=ticket_keyboard(ticket["id"]),
            )

        await query.edit_message_text(
            "فهرست درخواست‌های باز ارسال شد."
        )


# =====================================================
# TICKET HISTORY
# =====================================================

async def ticket_history(update, context):
    query = update.callback_query
    await query.answer()

    if not admin_only(query.from_user.id):
        return

    ticket_id = int(query.data.split(":")[1])
    ticket = get_ticket(ticket_id)

    if not ticket:
        await query.message.reply_text("درخواست پیدا نشد.")
        return

    messages = get_ticket_history(ticket_id)

    await query.message.reply_text(
        f"📜 تاریخچه درخواست #{ticket_id}"
    )

    for item in messages:
        sender = (
            "کاربر"
            if item["sender"] == "user"
            else "مدیریت"
        )

        await query.message.reply_text(
            f"{sender}:\n{item['message'] or 'فایل ارسال شده'}"
        )


# =====================================================
# CLOSE TICKET
# =====================================================

async def close_ticket_handler(update, context):
    query = update.callback_query
    await query.answer()

    if not admin_only(query.from_user.id):
        await query.edit_message_text("⛔ دسترسی ندارید.")
        return

    ticket_id = int(query.data.split(":")[1])
    ticket = get_ticket(ticket_id)

    if not ticket:
        await query.edit_message_text("درخواست پیدا نشد.")
        return

    if not close_ticket(ticket_id):
        await query.edit_message_text(
            "این درخواست قبلاً بسته شده است."
        )
        return

    try:
        await context.bot.send_message(
            ticket["user_id"],
            f"🔒 درخواست پشتیبانی #{ticket_id} بسته شد.",
        )
    except TelegramError:
        logger.warning("User notification failed")

    await query.edit_message_text(
        f"✅ درخواست #{ticket_id} بسته شد."
    )


# =====================================================
# ADMIN REPLY
# =====================================================

async def reply_command(update, context):
    if not admin_only(update.effective_user.id):
        return

    if len(context.args) < 2:
        await update.message.reply_text(
            "روش استفاده:\n"
            "/reply USER_ID متن پیام"
        )
        return

    try:
        user_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text(
            "شناسه کاربر معتبر نیست."
        )
        return

    user = get_user(user_id)

    if not user:
        await update.message.reply_text(
            "کاربر پیدا نشد."
        )
        return

    if user["blocked"]:
        await update.message.reply_text(
            "این کاربر مسدود شده است."
        )
        return

    text = " ".join(context.args[1:])

    try:
        await context.bot.send_message(
            user_id,
            f"📩 پاسخ پشتیبانی:\n\n{text}",
        )

        ticket = get_open_ticket(user_id)

        if ticket:
            save_message(
                ticket["id"],
                user_id,
                "admin",
                text,
            )

        await update.message.reply_text(
            "✅ پاسخ ارسال شد."
        )

    except TelegramError:
  
