import os
import re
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
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

# =====================================================
# CONFIG
# =====================================================

BOT_TOKEN = (
    os.getenv("TELEGRAM_BOT_TOKEN")
    or os.getenv("BOT_TOKEN")
    or ""
).strip()

ADMIN_IDS_RAW = os.getenv("ADMIN_IDS", os.getenv("ADMIN_ID", ""))
ADMIN_IDS = {
    int(item.strip())
    for item in ADMIN_IDS_RAW.split(",")
    if item.strip().isdigit()
}

DB_PATH = os.getenv("DB_PATH", "mahi_bot.db")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("MahiBot")

if not BOT_TOKEN:
    raise RuntimeError("متغیر BOT_TOKEN یا TELEGRAM_BOT_TOKEN تنظیم نشده است.")
if not ADMIN_IDS:
    raise RuntimeError("متغیر ADMIN_ID یا ADMIN_IDS تنظیم نشده است.")

# مقادیر نمایشی و ساختگی؛ اطلاعات پرداخت واقعی نیستند.
DEMO_CARD = "0000-0000-0000-0000"
DEMO_RIAL = "100000"
DEMO_TOMAN = "10000"

MENU_PROFILE = "👤 حساب کاربری"
MENU_SUPPORT = "🎫 پشتیبانی"
MENU_INFO = "📖 راهنما"
MENU_REQUEST = "📝 ثبت درخواست آزمایشی"
MENU_SAMPLE = "💳 اطلاعات نمونه"
MENU_HOME = "🏠 منوی اصلی"
MENU_CANCEL = "❌ لغو"

MAIN_KEYBOARD = ReplyKeyboardMarkup(
    [
        [MENU_PROFILE],
        [MENU_SUPPORT, MENU_INFO],
        [MENU_REQUEST, MENU_SAMPLE],
        [MENU_CANCEL],
    ],
    resize_keyboard=True,
)

# =====================================================
# DATABASE
# =====================================================

@contextmanager
def database():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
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
    with database() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                joined_at TEXT NOT NULL,
                blocked INTEGER NOT NULL DEFAULT 0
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
                FOREIGN KEY(ticket_id) REFERENCES tickets(id) ON DELETE CASCADE
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                description TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                reviewed_at TEXT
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
        db.execute("CREATE INDEX IF NOT EXISTS idx_ticket_user ON tickets(user_id)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_message_ticket ON messages(ticket_id)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_request_user ON requests(user_id)")


def is_admin(user_id):
    return user_id in ADMIN_IDS


def log_admin(admin_id, action):
    with database() as db:
        db.execute(
            "INSERT INTO admin_logs(admin_id, action, created_at) VALUES (?, ?, ?)",
            (admin_id, action, now_text()),
        )


def register_user(user):
    with database() as db:
        db.execute("""
            INSERT INTO users(user_id, username, first_name, joined_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username=excluded.username,
                first_name=excluded.first_name
        """, (user.id, user.username or "", user.first_name or "", now_text()))


def get_user(user_id):
    with database() as db:
        return db.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()


def is_blocked(user_id):
    user = get_user(user_id)
    return bool(user and user["blocked"])


def set_blocked(user_id, blocked):
    with database() as db:
        db.execute(
            "UPDATE users SET blocked=? WHERE user_id=?",
            (int(blocked), user_id),
        )


# =====================================================
# TICKETS AND MESSAGES
# =====================================================

def get_ticket(ticket_id):
    with database() as db:
        return db.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone()


def get_open_ticket(user_id):
    with database() as db:
        return db.execute("""
            SELECT * FROM tickets
            WHERE user_id=? AND status='open'
            ORDER BY id DESC LIMIT 1
        """, (user_id,)).fetchone()


def create_ticket(user_id):
    # BEGIN IMMEDIATE prevents two simultaneous updates creating duplicate open tickets.
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute("""
            SELECT id FROM tickets
            WHERE user_id=? AND status='open'
            ORDER BY id DESC LIMIT 1
        """, (user_id,)).fetchone()
        if existing:
            return existing["id"]
        cur = db.execute(
            "INSERT INTO tickets(user_id, status, created_at) VALUES (?, 'open', ?)",
            (user_id, now_text()),
        )
        return cur.lastrowid


def set_ticket_status(ticket_id, status):
    with database() as db:
        if status == "closed":
            db.execute("""
                UPDATE tickets SET status='closed', closed_at=?
                WHERE id=? AND status='open'
            """, (now_text(), ticket_id))
        else:
            db.execute("""
                UPDATE tickets SET status='open', closed_at=NULL
                WHERE id=? AND status='closed'
            """, (ticket_id,))


def get_open_tickets():
    with database() as db:
        return db.execute("""
            SELECT t.*, u.username, u.first_name
            FROM tickets t
            LEFT JOIN users u ON u.user_id=t.user_id
            WHERE t.status='open'
            ORDER BY t.created_at DESC LIMIT 50
        """).fetchall()


def get_ticket_history(ticket_id):
    with database() as db:
        return db.execute(
            "SELECT * FROM messages WHERE ticket_id=? ORDER BY id ASC",
            (ticket_id,),
        ).fetchall()


def save_message(ticket_id, user_id, sender, message=None, file_id=None, file_type=None):
    with database() as db:
        db.execute("""
            INSERT INTO messages(
                ticket_id, user_id, sender, message, file_id, file_type, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (ticket_id, user_id, sender, message, file_id, file_type, now_text()))


def get_message_content(message):
    if message.text:
        return message.text, None, None
    if message.photo:
        return message.caption or "تصویر", message.photo[-1].file_id, "photo"
    if message.document:
        return message.caption or "فایل", message.document.file_id, "document"
    if message.video:
        return message.caption or "ویدیو", message.video.file_id, "video"
    if message.voice:
        return message.caption or "پیام صوتی", message.voice.file_id, "voice"
    if message.audio:
        return message.caption or "صدا", message.audio.file_id, "audio"
    if message.animation:
        return message.caption or "انیمیشن", message.animation.file_id, "animation"
    if message.video_note:
        return "ویدیوی گرد", message.video_note.file_id, "video_note"
    return None, None, None


async def send_saved_file(bot, chat_id, file_id, file_type, caption=None):
    methods = {
        "photo": bot.send_photo,
        "document": bot.send_document,
        "video": bot.send_video,
        "voice": bot.send_voice,
        "audio": bot.send_audio,
        "animation": bot.send_animation,
    }
    if file_type == "video_note":
        return await bot.send_video_note(chat_id=chat_id, video_note=file_id)
    method = methods.get(file_type)
    if method:
        return await method(chat_id=chat_id, **{
            "photo" if file_type == "photo" else
            "document" if file_type == "document" else
            "video" if file_type == "video" else
            "voice" if file_type == "voice" else
            "audio" if file_type == "audio" else
            "animation": file_id
        }, caption=caption)
    return None


def ticket_keyboard(ticket_id):
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📜 تاریخچه", callback_data=f"history:{ticket_id}"),
            InlineKeyboardButton("🔒 بستن", callback_data=f"close:{ticket_id}"),
        ],
        [InlineKeyboardButton("🔓 بازکردن", callback_data=f"reopen:{ticket_id}")],
    ])


def admin_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📊 آمار", callback_data="stats")],
        [InlineKeyboardButton("🎫 تیکت‌های باز", callback_data="tickets")],
        [InlineKeyboardButton("📝 درخواست‌های آزمایشی", callback_data="requests")],
    ])


# =====================================================
# USER COMMANDS
# =====================================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or not update.message:
        return
    register_user(user)
    context.user_data.clear()
    if is_blocked(user.id):
        await update.message.reply_text("⛔ دسترسی شما محدود شده است.")
        return
    await update.message.reply_text(
        "سلام! به ربات خوش آمدید.\nاز منوی زیر یک گزینه انتخاب کنید.",
        reply_markup=MAIN_KEYBOARD,
    )


async def profile(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    register_user(user)
    if is_blocked(user.id):
        return
    data = get_user(user.id)
    with database() as db:
        ticket_count = db.execute(
            "SELECT COUNT(*) FROM tickets WHERE user_id=?", (user.id,)
        ).fetchone()[0]
        request_count = db.execute(
            "SELECT COUNT(*) FROM requests WHERE user_id=?", (user.id,)
        ).fetchone()[0]
    await update.message.reply_text(
        "👤 حساب کاربری\n\n"
        f"شناسه: {data['user_id']}\n"
        f"نام: {data['first_name'] or 'ثبت نشده'}\n"
        f"نام کاربری: @{data['username'] or 'ندارد'}\n"
        f"تعداد تیکت‌ها: {ticket_count}\n"
        f"تعداد درخواست‌های آزمایشی: {request_count}\n"
        f"عضویت: {data['joined_at'][:10]}",
        reply_markup=MAIN_KEYBOARD,
    )


async def guide(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "📖 راهنما\n\n"
        "• برای ارتباط با پشتیبانی، گزینه 🎫 پشتیبانی را بزنید.\n"
        "• می‌توانید متن، عکس یا فایل ارسال کنید.\n"
        "• برای پایان حالت پشتیبانی، /cancel را بفرستید.\n"
        "• درخواست آزمایشی از بخش مربوط ثبت می‌شود.\n"
        "• این نسخه به‌تنهایی سرویس VPN یا پرداخت واقعی ایجاد نمی‌کند.",
        reply_markup=MAIN_KEYBOARD,
    )


async def show_sample_info(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("📋 کپی شماره نمونه", copy_text=CopyTextButton(DEMO_CARD))],
        [InlineKeyboardButton("📋 کپی مبلغ ریالی نمونه", copy_text=CopyTextButton(DEMO_RIAL))],
        [InlineKeyboardButton("📋 کپی مبلغ تومانی نمونه", copy_text=CopyTextButton(DEMO_TOMAN))],
    ])
    await update.message.reply_text(
        "💳 اطلاعات نمایشی و ساختگی\n\n"
        f"شماره نمونه: {DEMO_CARD}\n"
        f"مبلغ به ریال: {DEMO_RIAL}\n"
        f"مبلغ به تومان: {DEMO_TOMAN}\n\n"
        "⚠️ این اطلاعات واقعی نیستند و برای پرداخت استفاده نمی‌شوند.",
        reply_markup=keyboard,
    )


# =====================================================
# SUPPORT MODE
# =====================================================

async def support(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    register_user(user)
    if is_blocked(user.id):
        await update.message.reply_text("⛔ دسترسی شما محدود شده است.")
        return
    ticket_id = create_ticket(user.id)
    context.user_data["support_mode"] = True
    await update.message.reply_text(
        f"🎫 تیکت شماره {ticket_id} فعال شد.\n"
        "پیام یا فایل خود را ارسال کنید.\nبرای خروج /cancel را بفرستید."
                )


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["support_mode"] = False
    context.user_data.pop("request_mode", None)
    await update.message.reply_text(
        "عملیات لغو شد.",
        reply_markup=MAIN_KEYBOARD,
    )


async def receive_support(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    message = update.message
    if not user or not message:
        return
    register_user(user)
    if is_blocked(user.id) or not context.user_data.get("support_mode"):
        return

    ticket = get_open_ticket(user.id)
    if not ticket:
        ticket_id = create_ticket(user.id)
        ticket = get_ticket(ticket_id)
    ticket_id = ticket["id"]

    body, file_id, file_type = get_message_content(message)
    if body is None:
        await message.reply_text("این نوع پیام پشتیبانی نمی‌شود.")
        return

    save_message(ticket_id, user.id, "user", body, file_id, file_type)
    admin_text = (
        "📩 پیام جدید پشتیبانی\n\n"
        f"🎫 تیکت: {ticket_id}\n"
        f"👤 کاربر: {user.first_name or 'بدون نام'}\n"
        f"🆔 شناسه: {user.id}\n"
        f"💬 پیام:\n{body[:3000]}"
    )

    delivered = False
    for admin_id in ADMIN_IDS:
        try:
            await context.bot.send_message(
                chat_id=admin_id,
                text=admin_text,
                reply_markup=ticket_keyboard(ticket_id),
            )
            if file_id:
                await send_saved_file(
                    context.bot, admin_id, file_id, file_type,
                    caption=f"فایل تیکت {ticket_id}",
                )
            delivered = True
        except TelegramError:
            logger.exception("Admin notification failed for %s", admin_id)

    await message.reply_text(
        "✅ پیام شما ثبت و برای مدیر ارسال شد." if delivered
        else "پیام شما ثبت شد، اما ارسال اعلان به مدیر ناموفق بود."
    )


# =====================================================
# DEMO REQUESTS
# =====================================================

async def begin_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["request_mode"] = True
    context.user_data["support_mode"] = False
    await update.message.reply_text(
        "شرح درخواست آزمایشی خود را در یک پیام بفرستید.\nبرای لغو /cancel را بفرستید."
    )


async def save_request(update: Update, context: ContextTypes.DEFAULT_TYPE, description: str):
    user = update.effective_user
    with database() as db:
        cur = db.execute("""
            INSERT INTO requests(user_id, description, status, created_at)
            VALUES (?, ?, 'pending', ?)
        """, (user.id, description[:3000], now_text()))
        request_id = cur.lastrowid

    await update.message.reply_text(
        f"✅ درخواست آزمایشی شماره {request_id} ثبت شد.",
        reply_markup=MAIN_KEYBOARD,
    )

    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ تأیید", callback_data=f"approve:{request_id}"),
        InlineKeyboardButton("❌ رد", callback_data=f"reject:{request_id}"),
    ]])
    text = (
        f"📝 درخواست آزمایشی شماره {request_id}\n\n"
        f"نام: {user.full_name}\nشناسه: {user.id}\n"
        f"نام کاربری: @{user.username or 'ندارد'}\n\n"
        f"شرح:\n{description[:3000]}"
    )
    for admin_id in ADMIN_IDS:
        try:
            await context.bot.send_message(admin_id, text, reply_markup=keyboard)
        except TelegramError:
            logger.exception("Request notification failed for %s", admin_id)


# =====================================================
# ADMIN PANEL / STATS
# =====================================================

def get_stats():
    with database() as db:
        return {
            "users": db.execute("SELECT COUNT(*) FROM users").fetchone()[0],
            "blocked": db.execute("SELECT COUNT(*) FROM users WHERE blocked=1").fetchone()[0],
            "tickets": db.execute("SELECT COUNT(*) FROM tickets").fetchone()[0],
            "opened": db.execute("SELECT COUNT(*) FROM tickets WHERE status='open'").fetchone()[0],
            "closed": db.execute("SELECT COUNT(*) FROM tickets WHERE status='closed'").fetchone()[0],
            "messages": db.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
            "requests": db.execute("SELECT COUNT(*) FROM requests").fetchone()[0],
        }


async def admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ دسترسی ندارید.")
        return
    await update.message.reply_text("⚙️ پنل مدیریت", reply_markup=admin_keyboard())


async def admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return
    admin_id = query.from_user.id
    if not is_admin(admin_id):
        await query.answer("دسترسی ندارید.", show_alert=True)
        return

    data = query.data or ""
    await query.answer()

    if data == "stats":
        s = get_stats()
        await query.edit_message_text(
            "📊 آمار ربات\n\n"
            f"کاربران: {s['users']}\nمسدود: {s['blocked']}\n"
            f"کل تیکت‌ها: {s['tickets']}\nباز: {s['opened']}\n"
            f"بسته: {s['closed']}\nپیام‌ها: {s['messages']}\n"
            f"درخواست‌های آزمایشی: {s['requests']}"
        )
        log_admin(admin_id, "view_stats")
        return

    if data == "tickets":
        tickets = get_open_tickets()
        if not tickets:
            await query.edit_message_text("تیکت بازی وجود ندارد.")
            return
        await query.edit_message_text(f"تعداد تیکت‌های باز: {len(tickets)}")
        for ticket in tickets:
            label = (
                f"🎫 تیکت: {ticket['id']}\n"
                f"🆔 کاربر: {ticket['user_id']}\n"
                f"👤 نام: {ticket['first_name'] or 'نامشخص'}\n"
                f"📅 تاریخ: {ticket['created_at'][:16]}"
            )
            await context.bot.send_message(
                chat_id=admin_id, text=label,
                reply_markup=ticket_keyboard(ticket["id"]),
            )
        log_admin(admin_id, "view_tickets")
        return

    if data == "requests":
        with database() as db:
            rows = db.execute("""
                SELECT id, user_id, description, created_at
                FROM requests WHERE status='pending'
                ORDER BY id DESC LIMIT 20
            """).fetchall()
        if not rows:
            await query.edit_message_text("درخواست در انتظار بررسی وجود ندارد.")
            return
        await query.edit_message_text(f"درخواست‌های در انتظار: {len(rows)}")
        for row in rows:
            keyboard = InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ تأیید", callback_data=f"approve:{row['id']}"),
                InlineKeyboardButton("❌ رد", callback_data=f"reject:{row['id']}"),
            ]])
            await context.bot.send_message(
                admin_id,
                f"📝 درخواست {row['id']}\nکاربر: {row['user_id']}\n\n{row['description'][:2500]}",
                reply_markup=keyboard,
            )
        log_admin(admin_id, "view_requests")
        return

    match = re.fullmatch(r"(close|reopen|history|approve|reject):(\d+)", data)
    if not match:
        return

    action, number = match.group(1), int(match.group(2))

    if action in ("approve", "reject"):
        new_status = "approved" if action == "approve" else "rejected"
        with database() as db:
            cur = db.execute("""
                UPDATE requests SET status=?, reviewed_at=?
                WHERE id=? AND status='pending'
            """, (new_status, now_text(), number))
            row = db.execute("SELECT user_id FROM requests WHERE id=?", (number,)).fetchone()
        if cur.rowcount != 1 or not row:
            await query.edit_message_text("این درخواست پیدا نشد یا قبلاً بررسی شده است.")
            return
        await query.edit_message_text(
            f"{'✅ تأیید' if action == 'approve' else '❌ رد'} درخواست {number} ثبت شد."
        )
        try:
            await context.bot.send_message(
                row["user_id"],
                "✅ درخواست آزمایشی شما تأیید شد." if action == "approve"
                else "❌ درخواست آزمایشی شما رد شد.",
            )
        except TelegramError:
            logger.exception("Request status notification failed")
        log_admin(admin_id, f"{action}_request:{number}")
        return

    ticket = get_ticket(number)
    if not ticket:
        await query.edit_message_text("تیکت پیدا نشد.")
        return

    if action == "history":
        history = get_ticket_history(number)
        if not history:
            await query.edit_message_text(f"📜 تاریخچه تیکت {number} خالی است.")
            return
        lines = [f"📜 تاریخچه تیکت {number}"]
        for item in history[-30:]:
            sender = "کاربر" if item["sender"] == "user" else "مدیر"
            lines.append(f"\n{sender}: {(item['message'] or item['file_type'] or 'فایل')[:700]}")
        output = "\n".join(lines)
        await query.edit_message_text(output[:4000])
        return

    if action == "close":
        if ticket["status"] == "closed":
            await query.edit_message_text("این تیکت قبلاً بسته شده است.")
            return
        set_ticket_status(number, "closed")
        await query.edit_message_text(f"🔒 تیکت {number} بسته شد.")
        try:
            await context.bot.send_message(ticket["user_id"], f"تیکت شماره {number} توسط پشتیبانی بسته شد.")
        except TelegramError:
            logger.exception("Ticket close notification failed")
        log_admin(admin_id, f"close_ticket:{number}")
        return

    if action == "reopen":
        if ticket["status"] == "open":
            await query.edit_message_text("این تیکت از قبل باز است.")
            return
        set_ticket_status(number, "open")
        await query.edit_message_text(f"🔓 تیکت {number} دوباره باز شد.")
        try:
            await context.bot.send_message(ticket["user_id"], f"تیکت شماره {number} دوباره باز شد. برای ارسال پیام، گزینه پشتیبانی را بزنید.")
        except TelegramError:
            logger.exception("Ticket reopen notification failed")
        log_admin(admin_id, f"reopen_ticket:{number}")


# =====================================================
# ADMIN REPLY / BLOCKING
# =====================================================

async def reply_to_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ دسترسی ندارید.")
        return
    parts = (update.message.text or "").split(maxsplit=2)
    if len(parts) < 3 or not parts[1].isdigit():
        await update.message.reply_text("فرمت صحیح:\n/reply شناسه_کاربر متن پاسخ")
        return
    user_id = int(parts[1])
    reply_text = parts[2]
    try:
        await context.bot.send_message(user_id, f"💬 پاسخ پشتیبانی:\n\n{reply_text}")
        await update.message.reply_text("✅ پاسخ ارسال شد.")
        ticket = get_open_ticket(user_id)
        if ticket:
            save_message(ticket["id"], user_id, "admin", reply_text)
    except TelegramError:
        logger.exception("Admin reply failed")
        await update.message.reply_text("❌ ارسال پاسخ انجام نشد.")


async def block_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("فرمت: /block شناسه_کاربر")
        return
    user_id = int(context.args[0])
    set_blocked(user_id, True)
    log_admin(update.effective_user.id, f"block_user:{user_id}")
    await update.message.reply_text("✅ کاربر مسدود شد.")


async def unblock_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("فرمت: /unblock شناسه_کاربر")
        return
    user_id = int(context.args[0])
    set_blocked(user_id, False)
    log_admin(update.effective_user.id, f"unblock_user:{user_id}")
    await update.message.reply_text("✅ مسدودیت کاربر برداشته شد.")


# =====================================================
# TEXT ROUTER
# =====================================================

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return
    user = update.effective_user
    text = (update.message.text or "").strip()
    if not text:
        return
    register_user(user)
    if is_blocked(user.id):
        await update.message.reply_text("⛔ دسترسی شما محدود شده است.")
        return

    if text == MENU_CANCEL:
        await cancel(update, context)
        return
    if text == MENU_HOME:
        context.user_data.clear()
        await update.message.reply_text("🏠 منوی اصلی", reply_markup=MAIN_KEYBOARD)
        return

    if text == MENU_PROFILE:
        context.user_data.clear()
        await profile(update, context)
        return
    if text == MENU_SUPPORT:
        context.user_data["request_mode"] = False
        await support(update, context)
        return
    if text == MENU_INFO:
        context.user_data.clear()
        await guide(update, context)
        return
    if text == MENU_REQUEST:
        await begin_request(update, context)
        return
    if text == MENU_SAMPLE:
        context.user_data.clear()
        await show_sample_info(update, context)
        return

    if context.user_data.get("request_mode"):
        context.user_data.pop("request_mode", None)
        await save_request(update, context, text)
        return

    if context.user_data.get("support_mode"):
        await receive_support(update, context)
        return

    await update.message.reply_text(
        "لطفاً یکی از گزینه‌های منو را انتخاب کنید.",
        reply_markup=MAIN_KEYBOARD,
    )


async def handle_nontext_support(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.user_data.get("support_mode"):
        await receive_support(update, context)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.error("Unhandled exception while processing update", exc_info=context.error)


# =====================================================
# MAIN
# =====================================================

def main():
    init_db()
    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CommandHandler("admin", admin_panel))
    app.add_handler(CommandHandler("reply", reply_to_user))
    app.add_handler(CommandHandler("block", block_user))
    app.add_handler(CommandHandler("unblock", unblock_user))

    app.add_handler(CallbackQueryHandler(admin_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_handler(
        MessageHandler(
            (filters.PHOTO | filters.Document.ALL | filters.VIDEO |
             filters.VOICE | filters.AUDIO | filters.ANIMATION | filters.VIDEO_NOTE)
            & ~filters.COMMAND,
            handle_nontext_support,
        )
    )

    app.add_error_handler(error_handler)
    logger.info("Bot is starting")
    app.run_polling()


if __name__ == "__main__":
    main()
