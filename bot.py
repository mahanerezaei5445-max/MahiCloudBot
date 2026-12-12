import os
import re
import time
import asyncio
import sqlite3
import logging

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
    or ""
).strip()

ADMIN_IDS_RAW = os.getenv(
    "ADMIN_IDS",
    os.getenv("ADMIN_ID", "")
)

ADMIN_IDS = {
    int(x.strip())
    for x in ADMIN_IDS_RAW.split(",")
    if x.strip().isdigit()
}

DB_PATH = os.getenv("DB_PATH", "mahi_bot.db")

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN تنظیم نشده است.")

if not ADMIN_IDS:
    raise RuntimeError("ADMIN_ID تنظیم نشده است.")


# =====================================================
# LOGGING
# =====================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)

logger = logging.getLogger("MahiSupport")


# =====================================================
# DATABASE
# =====================================================

@contextmanager
def database():

    db = sqlite3.connect(
        DB_PATH,
        timeout=30,
    )

    db.row_factory = sqlite3.Row

    try:
        db.execute("PRAGMA foreign_keys=ON")
        yield db
        db.commit()

    except Exception:
        db.rollback()
        raise

    finally:
        db.close()


def now():

    return datetime.now(
        timezone.utc
    ).isoformat()


def init_db():

    with database() as db:

        db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                joined_at TEXT NOT NULL,
                blocked INTEGER DEFAULT 0
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS tickets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'open',
                created_at TEXT NOT NULL,
                closed_at TEXT
            )
        """)

        db.execute("""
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
                    ON DELETE CASCADE
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS admin_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                admin_id INTEGER NOT NULL,
                action TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)

        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_ticket_user
            ON tickets(user_id)
        """)

        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_message_ticket
            ON messages(ticket_id)
        """)


# =====================================================
# ADMIN FUNCTIONS
# =====================================================

def is_admin(user_id):

    return user_id in ADMIN_IDS


def log_admin(admin_id, action):

    with database() as db:

        db.execute(
            """
            INSERT INTO admin_logs
            (admin_id, action, created_at)
            VALUES (?, ?, ?)
            """,
            (admin_id, action, now()),
        )


# =====================================================
# USER FUNCTIONS
# =====================================================

def register_user(user):

    with database() as db:

        db.execute(
            """
            INSERT INTO users
            (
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
            """,
            (
                user.id,
                user.username or "",
                user.first_name or "",
                now(),
            ),
        )


def get_user(user_id):

    with database() as db:

        return db.execute(
            "SELECT * FROM users WHERE user_id=?",
            (user_id,),
        ).fetchone()


def is_blocked(user_id):

    user = get_user(user_id)

    return bool(
        user and user["blocked"]
    )


def set_blocked(user_id, value):

    with database() as db:

        db.execute(
            """
            UPDATE users
            SET blocked=?
            WHERE user_id=?
            """,
            (int(value), user_id),
        )


def get_all_users():

    with database() as db:

        return db.execute(
            """
            SELECT user_id
            FROM users
            WHERE blocked=0
            """
        ).fetchall()


# =====================================================
# TICKET FUNCTIONS
# =====================================================

def get_ticket(ticket_id):

    with database() as db:

        return db.execute(
            """
            SELECT *
            FROM tickets
            WHERE id=?
            """,
            (ticket_id,),
        ).fetchone()


def get_open_ticket(user_id):

    with database() as db:

        return db.execute(
            """
            SELECT *
            FROM tickets
            WHERE user_id=?
            AND status='open'
            ORDER BY id DESC
            LIMIT 1
            """,
            (user_id,),
        ).fetchone()


def create_ticket(user_id):

    with database() as db:

        db.execute("BEGIN IMMEDIATE")

        existing = db.execute(
            """
            SELECT id
            FROM tickets
            WHERE user_id=?
            AND status='open'
            LIMIT 1
            """,
            (user_id,),
        ).fetchone()

        if existing:
            return existing["id"]

        cursor = db.execute(
            """
            INSERT INTO tickets
            (user_id, status, created_at)
            VALUES (?, 'open', ?)
            """,
            (user_id, now()),
        )

        return cursor.lastrowid


def close_ticket_db(ticket_id):

    with database() as db:

        db.execute(
            """
            UPDATE tickets
            SET status='closed',
                closed_at=?
            WHERE id=?
            AND status='open'
            """,
            (now(), ticket_id),
        )


def reopen_ticket_db(ticket_id):

    with database() as db:

        db.execute(
            """
            UPDATE tickets
            SET status='open',
                closed_at=NULL
            WHERE id=?
            AND status='closed'
            """,
            (ticket_id,),
        )


def get_open_tickets():

    with database() as db:

        return db.execute(
            """
            SELECT
                tickets.*,
                users.username,
                users.first_name
            FROM tickets
            LEFT JOIN users
            ON tickets.user_id=users.user_id
            WHERE tickets.status='open'
            ORDER BY tickets.created_at DESC
            LIMIT 50
            """
        ).fetchall()


def get_ticket_history(ticket_id):

    with database() as db:

        return db.execute(
            """
            SELECT *
            FROM messages
            WHERE ticket_id=?
            ORDER BY id ASC
            """,
            (ticket_id,),
        ).fetchall()


def save_message(
    ticket_id,
    user_id,
    sender,
    message=None,
    file_id=None,
    file_type=None,
):

    with database() as db:

        db.execute(
            """
            INSERT INTO messages
            (
                ticket_id,
                user_id,
                sender,
                message,
                file_id,
                file_type,
                created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ticket_id,
                user_id,
                sender,
                message,
                file_id,
                file_type,
                now(),
            ),
        )


# =====================================================
# STATISTICS
# =====================================================

def get_stats():

    with database() as db:

        return {
            "users": db.execute(
                "SELECT COUNT(*) FROM users"
            ).fetchone()[0],

            "blocked": db.execute(
                "SELECT COUNT(*) FROM users WHERE blocked=1"
            ).fetchone()[0],

            "tickets": db.execute(
                "SELECT COUNT(*) FROM tickets"
            ).fetchone()[0],

            "opened": db.execute(
                "SELECT COUNT(*) FROM tickets WHERE status='open'"
            ).fetchone()[0],

            "closed": db.execute(
                "SELECT COUNT(*) FROM tickets WHERE status='closed'"
            ).fetchone()[0],

            "messages": db.execute(
                "SELECT COUNT(*) FROM messages"
            ).fetchone()[0],
        }


# =====================================================
# KEYBOARDS
# =====================================================

def main_keyboard():

    return ReplyKeyboardMarkup(
        [
            ["👤 حساب کاربری"],
            ["🎫 پشتیبانی", "📖 راهنما"],
            ["❌ لغو"],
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
        ],
        [
            InlineKeyboardButton(
                "🎫 تیکت‌های باز",
                callback_data="tickets",
            ),
        ],
    ])


def ticket_keyboard(ticket_id):

    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "📜 تاریخچه",
                callback_data=f"history:{ticket_id}",
            ),
            InlineKeyboardButton(
                "🔒 بستن",
                callback_data=f"close:{ticket_id}",
            ),
        ],
        [
            InlineKeyboardButton(
                "🔓 بازکردن",
                callback_data=f"reopen:{ticket_id}",
            ),
        ],
    ])


# =====================================================
# MESSAGE HANDLING
# =====================================================

def get_message_content(message):

    if message.text:
        return message.text, None, None

    if message.photo:
        return (
            message.caption or "تصویر",
            message.photo[-1].file_id,
            "photo",
        )

    if message.document:
        return (
            message.caption or "فایل",
            message.document.file_id,
            "document",
        )

    if message.video:
        return (
            message.caption or "ویدیو",
            message.video.file_id,
            "video",
        )

    if message.voice:
        return (
            message.caption or "پیام صوتی",
            message.voice.file_id,
            "voice",
        )

    if message.audio:
        return (
            message.caption or "صدا",
            message.audio.file_id,
            "audio",
        )

    if message.animation:
        return (
            message.caption or "انیمیشن",
            message.animation.file_id,
            "animation",
        )

    if message.video_note:
        return (
            "ویدیوی گرد",
            message.video_note.file_id,
            "video_note",
        )

    return None, None, None


async def send_saved_file(
    bot,
    chat_id,
    file_id,
    file_type,
    caption=None,
):

    methods = {
        "photo": bot.send_photo,
        "document": bot.send_document,
        "video": bot.send_video,
        "voice": bot.send_voice,
        "audio": bot.send_audio,
        "animation": bot.send_animation,
    }

    if file_type == "video_note":

        return await bot.send_video_note(
            chat_id,
            file_id,
        )

    method = methods.get(file_type)

    if not method:
        return None

    return await method(
        chat_id,
        file_id,
        caption=caption,
    )


# =====================================================
# START
# =====================================================

async def start(update, context):

    user = update.effective_user

    register_user(user)

    if is_blocked(user.id):

        await update.message.reply_text(
            "دسترسی شما محدود شده است."
        )

        return

    await update.message.reply_text(
        "سلام! به ربات پشتیبانی خوش آمدید.",
        reply_markup=main_keyboard(),
    )


# =====================================================
# PROFILE
# =====================================================

async def profile(update, context):

    user = update.effective_user

    register_user(user)

    if is_blocked(user.id):
        return

    data = get_user(user.id)

    await update.message.reply_text(
        "👤 حساب کاربری\n\n"
        f"شناسه: {data['user_id']}\n"
        f"نام: {data['first_name']}\n"
        f"نام کاربری: @{data['username'] or 'ندارد'}\n"
        f"عضویت: {data['joined_at'][:10]}"
    )


# =====================================================
# SUPPORT
# =====================================================

async def support(update, context):

    user = update.effective_user

    register_user(user)

    if is_blocked(user.id):
        return

    ticket_id = create_ticket(user.id)

    context.user_data["support_mode"] = True

    await update.message.reply_text(
        f"🎫 تیکت شماره {ticket_id} فعال شد.\n\n"
        "پیام یا فایل خود را ارسال کنید.\n"
        "برای خروج /cancel را بفرستید."
    )


async def cancel(update, context):

    context.user_data["support_mode"] = False

    await update.message.reply_text(
        "حالت پشتیبانی غیرفعال شد.",
        reply_markup=main_keyboard(),
    )


async def receive_support(update, context):

    user = update.effective_user

    if not user:
        return

    register_user(user)

    if is_blocked(user.id):
        return

    if not context.user_data.get("support_mode"):
        return

    ticket = get_open_ticket(user.id)

    if not ticket:

        ticket_id = create_ticket(user.id)
        ticket = get_ticket(ticket_id)

    ticket_id = ticket["id"]

    message_text, file_id, file_type = get_message_content(
        update.message
    )

    if message_text is None:
        await update.message.reply_text(
            "این نوع پیام پشتیبانی نمی‌شود."
        )
        return

    save_message(
        ticket_id,
        user.id,
        "user",
        message_text,
        file_id,
        file_type,
    )

    admin_text = (
        "📩 پیام جدید پشتیبانی\n\n"
        f"🎫 تیکت: {ticket_id}\n"
        f"👤 کاربر: {user.first_name}\n"
        f"🆔 شناسه: {user.id}\n"
        f"💬 پیام:\n{message_text}"
    )

    delivered = False

    for admin_id in ADMIN_IDS:

        try:

            await context.bot.send_message(
                admin_id,
                admin_text,
                reply_markup=ticket_keyboard(ticket_id),
            )

            if file_id:

                await send_saved_file(
                    context.bot,
                    admin_id,
                    file_id,
                    file_type,
                    caption=f"فایل تیکت {ticket_id}",
                )

            delivered = True

        except TelegramError:

            logger.exception(
                "Admin notification failed: %s",
                admin_id,
            )

    if delivered:

        await update.message.reply_text(
            "✅ پیام شما ثبت و ارسال شد."
        )

    else:

        await update.message.reply_text(
            "پیام ثبت شد، اما ارسال به مدیر ناموفق بود."
        )


# =====================================================
# ADMIN PANEL
# =====================================================

async def admin_panel(update, context):

    if not is_admin(update.effective_user.id):
        return

    await update.message.reply_text(
        "پنل مدیریت",
        reply_markup=admin_keyboard(),
    )


# =====================================================
# ADMIN CALLBACKS
# =====================================================

async def admin_callback(update, context):

    query = update.callback_query

    user_id = query.from_user.id

    if not is_admin(user_id):

        await query.answer(
            "دسترسی ندارید.",
            show_alert=True,
        )

        return

    await query.answer()

    data = query.data

    if data == "stats":

        stats = get_stats()

        text = (
            "📊 آمار ربات\n\n"
            f"کاربران: {stats['users']}\n"
            f"مسدود: {stats['blocked']}\n"
            f"کل تیکت‌ها: {stats['tickets']}\n"
            f"باز: {stats['opened']}\n"
            f"بسته: {stats['closed']}\n"
            f"پیام‌ها: {stats['messages']}"
        )

        await query.edit_message_text(text)

        log_admin(user_id, "view_stats")

        return

    if data == "tickets":

        tickets = get_open_tickets()

        if not tickets:

            await query.edit_message_text(
                "تیکت بازی وجود ندارد."
            )

            return

        await query.edit_message_text(
            f"تعداد تیکت‌های باز: {len(tickets)}"
        )

        for ticket in tickets:

            text = (
                f"🎫 تیکت: {ticket['id']}\n"
                f"🆔 کاربر: {ticket['user_id']}\n"
                f"👤 نام: {ticket['first_name'] or 'نامشخص'}\n"
                f"📅 تاریخ: {ticket['created_at'][:16]}"
            )

            await context.bot.send_message(
                user_id,
                text,
                reply_markup=ticket_keyboard(ticket["id"]),
            )

        log_admin(user_id, "view_tickets")

        return

    match = re.fullmatch(
        r"(close|reopen|history):(\d+)",
        data,
    )

    if not match:
        return

    action = match.group(1)
    ticket_id = int(match.group(2))

    ticket = get_ticket(ticket_id)

    if not ticket:

        await query.edit_message_text(
            "تیکت پیدا نشد."
        )

        return

    if action == "close":

        if ticket["status"] == "closed":

            await query.edit_message_text(
                "این تیکت قبلاً بسته شده است."
            )

            return

        close_ticket_db(ticket_id)

        log_admin(
            user_id,
            f"close_ticket:{ticket_id}",
        )

        await query.edit_message_text(
            f"🔒 تیکت {ticket_id} بسته شد."
        )

        try:

            await context.bot.send_message(
                ticket["user_id"],
                f"تیکت شماره {ticket_id} بسته شد.",
            )

        except TelegramError:

            logger.exception(
                "Ticket close notification failed."
            )

        return

    if action == "reopen":

        if ticket["status"] == "open":

            await query.edit_message_text(
                "این تیکت از قبل باز است."
            )

            return

        reopen_ticket_db(ticket_id)

        log_admin(            user_id,
            f"reopen_ticket:{ticket_id}",
        )

        await query.edit_message_text(
            f"🔓 تیکت {ticket_id} دوباره باز شد."
        )

        try:
            await context.bot.send_message(
                ticket["user_id"],
                f"تیکت شماره {ticket_id} دوباره باز شد."
            )
        except TelegramError:
            logger.exception("Ticket reopen notification failed.")

        return

    if action == "history":

        history = get_ticket_history(ticket_id)

        if not history:
            await query.edit_message_text(
                "تاریخچه این تیکت خالی است."
            )
            return

        await query.edit_message_text(
            f"📜 تاریخچه تیکت {ticket_id}"
        )

        for item in history:
            text = (
                f"فرستنده: {item['sender']}\n"
                f"پیام: {item['message'] or 'فایل'}\n"
                f"تاریخ: {item['created_at'][:16]}"
            )

            await context.bot.send_message(
                user_id,
                text,
            )

            if item["file_id"]:
                try:
                    await send_saved_file(
                        context.bot,
                        user_id,
                        item["file_id"],
                        item["file_type"],
                        caption="فایل تاریخچه",
                    )
                except TelegramError:
                    logger.exception("History file delivery failed.")

        log_admin(
            user_id,
            f"history:{ticket_id}",
        )


# =====================================================
# ADMIN REPLY
# =====================================================

async def reply_command(update, context):

    if not is_admin(update.effective_user.id):
        return

    if len(context.args) < 2:
        await update.message.reply_text(
            "فرمت صحیح:\n/reply TICKET_ID متن پاسخ"
        )
        return

    try:
        ticket_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("شناسه تیکت نامعتبر است.")
        return

    ticket = get_ticket(ticket_id)

    if not ticket:
        await update.message.reply_text("تیکت پیدا نشد.")
        return

    if ticket["status"] != "open":
        await update.message.reply_text("این تیکت بسته است.")
        return

    answer = " ".join(context.args[1:])

    try:
        await context.bot.send_message(
            ticket["user_id"],
            f"📩 پاسخ پشتیبانی:\n\n{answer}",
        )

        save_message(
            ticket_id,
            ticket["user_id"],
            "admin",
            answer,
        )

        log_admin(
            update.effective_user.id,
            f"reply:{ticket_id}",
        )

        await update.message.reply_text("✅ پاسخ ارسال شد.")

    except Forbidden:
        await update.message.reply_text(
            "کاربر ربات را مسدود کرده است."
        )

    except TelegramError:
        logger.exception("Reply failed.")
        await update.message.reply_text("ارسال پاسخ ناموفق بود.")


# =====================================================
# BLOCK / UNBLOCK
# =====================================================

async def block_command(update, context):

    if not is_admin(update.effective_user.id):
        return

    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("/block USER_ID")
        return

    target = int(context.args[0])

    if target in ADMIN_IDS:
        await update.message.reply_text(
            "نمی‌توان مدیر را مسدود کرد."
        )
        return

    if not get_user(target):
        await update.message.reply_text("کاربر پیدا نشد.")
        return

    set_blocked(target, True)

    log_admin(
        update.effective_user.id,
        f"block:{target}",
    )

    await update.message.reply_text("کاربر مسدود شد.")


async def unblock_command(update, context):

    if not is_admin(update.effective_user.id):
        return

    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("/unblock USER_ID")
        return

    target = int(context.args[0])

    if not get_user(target):
        await update.message.reply_text("کاربر پیدا نشد.")
        return

    set_blocked(target, False)

    log_admin(
        update.effective_user.id,
        f"unblock:{target}",
    )

    await update.message.reply_text("محدودیت کاربر برداشته شد.")


# =====================================================
# BROADCAST
# =====================================================

async def broadcast_command(update, context):

    if not is_admin(update.effective_user.id):
        return

    if not context.args:
        await update.message.reply_text(
            "/broadcast متن پیام"
        )
        return

    message = " ".join(context.args)
    users = get_all_users()

    success = 0
    failed = 0

    status = await update.message.reply_text(
        "ارسال پیام شروع شد..."
    )

    for user in users:
        try:
            await context.bot.send_message(
                user["user_id"],
                message,
            )
            success += 1
            await asyncio.sleep(0.05)

        except RetryAfter as error:
            await asyncio.sleep(float(error.retry_after) + 1)

            try:
                await context.bot.send_message(
                    user["user_id"],
                    message,
                )
                success += 1
            except TelegramError:
                failed += 1

        except TelegramError:
            failed += 1

    log_admin(
        update.effective_user.id,
        "broadcast",
    )

    await status.edit_text(
        "📢 ارسال تمام شد.\n\n"
        f"موفق: {success}\n"
        f"ناموفق: {failed}"
    )


# =====================================================
# HELP
# =====================================================

async def help_command(update, context):

    text = (
        "📖 راهنمای ربات\n\n"
        "/start - شروع\n"
        "/cancel - لغو پشتیبانی\n"
    )

    if is_admin(update.effective_user.id):
        text += (
            "\nدستورات مدیریت:\n"
            "/admin\n"
            "/reply TICKET_ID TEXT\n"
            "/block USER_ID\n"
            "/unblock USER_ID\n"
            "/broadcast TEXT"
        )

    await update.message.reply_text(text)


# =====================================================
# TEXT ROUTER
# =====================================================

async def text_router(update, context):

    if not update.message:
        return

    text = update.message.text or ""

    if text == "👤 حساب کاربری":
        await profile(update, context)

    elif text == "🎫 پشتیبانی":
        await support(update, context)

    elif text == "📖 راهنما":
        await help_command(update, context)

    elif text == "❌ لغو":
        await cancel(update, context)

    elif context.user_data.get("support_mode"):
        await receive_support(update, context)


# =====================================================
# ERROR HANDLER
# =====================================================

async def error_handler(update, context):

    error = context.error

    logger.error(
        "Unhandled error: %s",
        error,
        exc_info=(
            type(error),
            error,
            error.__traceback__,
        ) if error else None,
    )


# =====================================================
# MAIN
# =====================================================

def main():

    init_db()

    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .build()
    )

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("cancel", cancel))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("admin", admin_panel))
    application.add_handler(CommandHandler("reply", reply_command))
    application.add_handler(CommandHandler("block", block_command))
    application.add_handler(CommandHandler("unblock", unblock_command))
    application.add_handler(CommandHandler("broadcast", broadcast_command))

    application.add_handler(
        CallbackQueryHandler(admin_callback)
    )

    application.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            text_router,
        )
    )

    application.add_handler(
        MessageHandler(
            (
                filters.PHOTO
                | filters.Document.ALL
                | filters.VIDEO
                | filters.VOICE
                | filters.AUDIO
                | filters.ANIMATION
                | filters.VIDEO_NOTE
            ),
            receive_support,
        )
    )

    application.add_error_handler(error_handler)

    logger.info("Mahi Support Bot started.")

    application.run_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=False,
    )


if __name__ == "__main__":
    main()
      
