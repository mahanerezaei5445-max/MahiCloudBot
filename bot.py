
import os
import logging
import sqlite3
from datetime import datetime, timezone

from telegram import (
    Update,
    ReplyKeyboardMarkup,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

# ==================== CONFIG ====================

TOKEN = (
    os.getenv("TELEGRAM_BOT_TOKEN")
    or os.getenv("BOT_TOKEN")
    or os.getenv("TELEGRAM_TOKEN")
    or os.getenv("TOKEN")
)

ADMIN_ID = os.getenv("ADMIN_ID", "").strip()
DB_PATH = os.getenv("DB_PATH", "mahan_cloud.db")

PAYMENT_INFO = os.getenv(
    "PAYMENT_INFO",
    "اطلاعات پرداخت تنظیم نشده است."
)

if ADMIN_ID:
    try:
        ADMIN_ID = int(ADMIN_ID)
    except ValueError:
        raise ValueError("ADMIN_ID must be numeric.")
else:
    ADMIN_ID = None

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)

logger = logging.getLogger(__name__)

MENU = ReplyKeyboardMarkup(
    [
        ["👤 حساب کاربری", "🛒 ثبت سفارش"],
        ["📦 سفارش‌های من", "💳 اطلاعات پرداخت"],
        ["💬 پشتیبانی", "ℹ️ راهنما"],
        ["🏠 منوی اصلی"],
    ],
    resize_keyboard=True,
)

# ==================== DATABASE ====================

def connect_db():
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with connect_db() as conn:

        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                created_at TEXT
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                description TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS support (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                message TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)


def now():
    return datetime.now(timezone.utc).isoformat()


def save_user(user):
    with connect_db() as conn:
        conn.execute("""
            INSERT INTO users (
                user_id, username, first_name, created_at
            )
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                first_name = excluded.first_name
        """, (
            user.id,
            user.username or "",
            user.first_name or "",
            now(),
        ))


def create_order(user_id, description):
    with connect_db() as conn:
        cur = conn.execute("""
            INSERT INTO orders (
                user_id, description, status, created_at
            )
            VALUES (?, ?, 'pending', ?)
        """, (user_id, description, now()))

        return cur.lastrowid


def get_orders(user_id):
    with connect_db() as conn:
        return conn.execute("""
            SELECT * FROM orders
            WHERE user_id = ?
            ORDER BY id DESC
            LIMIT 10
        """, (user_id,)).fetchall()


def get_stats():
    with connect_db() as conn:
        users = conn.execute(
            "SELECT COUNT(*) FROM users"
        ).fetchone()[0]

        orders = conn.execute(
            "SELECT COUNT(*) FROM orders"
        ).fetchone()[0]

        pending = conn.execute("""
            SELECT COUNT(*) FROM orders
            WHERE status = 'pending'
        """).fetchone()[0]

    return users, orders, pending


def get_order(order_id):
    with connect_db() as conn:
        return conn.execute(
            "SELECT * FROM orders WHERE id = ?",
            (order_id,),
        ).fetchone()


def update_order(order_id, status):
    with connect_db() as conn:
        cur = conn.execute("""
            UPDATE orders
            SET status = ?
            WHERE id = ?
        """, (status, order_id))

        return cur.rowcount > 0


# ==================== HELPERS ====================

def is_admin(user_id):
    return ADMIN_ID is not None and user_id == ADMIN_ID


def main_menu_text():
    return "به منوی اصلی Mahan Cloud خوش آمدی."


# ==================== START ====================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user

    if not user or not update.message:
        return

    save_user(user)
    context.user_data.clear()

    await update.message.reply_text(
        f"سلام {user.first_name or 'دوست عزیز'}!\n\n"
        "به Mahan Cloud خوش آمدی.\n"
        "از منوی زیر استفاده کن.",
        reply_markup=MENU,
    )


# ==================== PROFILE ====================

async def profile(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user

    if not user:
        return

    save_user(user)

    username = (
        f"@{user.username}"
        if user.username
        else "ندارد"
    )

    await update.message.reply_text(
        "👤 حساب کاربری\n\n"
        f"نام: {user.first_name or 'نامشخص'}\n"
        f"نام کاربری: {username}\n"
        f"شناسه: {user.id}",
        reply_markup=MENU,
    )


# ==================== NEW ORDER ====================

async def order_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["waiting_order"] = True

    await update.message.reply_text(
        "🛒 ثبت درخواست\n\n"
        "توضیح درخواستت را ارسال کن.\n"
        "این بخش سفارش آزمایشی ثبت می‌کند و پرداخت یا "
        "فعال‌سازی خودکار انجام نمی‌دهد.\n\n"
        "برای لغو از /cancel استفاده کن.",
        reply_markup=MENU,
    )


async def save_order(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return

    user = update.effective_user
    description = (update.message.text or "").strip()

    if not context.user_data.get("waiting_order"):
        return

    if not description:
        await update.message.reply_text("توضیح سفارش خالی است.")
        return

    if len(description) > 1000:
        await update.message.reply_text(
            "توضیح بیش از حد طولانی است. حداکثر ۱۰۰۰ کاراکتر."
        )
        return

    save_user(user)

    order_id = create_order(user.id, description)

    context.user_data.pop("waiting_order", None)

    await update.message.reply_text(
        f"✅ درخواست شماره {order_id} ثبت شد.\n"
        "وضعیت: در انتظار بررسی\n"
        "این ثبت به معنی پرداخت یا فعال‌سازی سرویس نیست.",
        reply_markup=MENU,
    )

    if ADMIN_ID is not None:
        try:
            await context.bot.send_message(
                ADMIN_ID,
                "📥 درخواست جدید\n\n"
                f"شماره: {order_id}\n"
                f"کاربر: {user.id}\n"
                f"نام: {user.full_name}\n"
                f"شرح: {description}",
            )
        except Exception:
            logger.exception("Admin notification failed")


# ==================== MY ORDERS ====================

async def my_orders(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user

    if not user:
        return

    orders = get_orders(user.id)

    if not orders:
        await update.message.reply_text(
            "هنوز درخواستی ثبت نکرده‌ای.",
            reply_markup=MENU,
        )
        return

    lines = ["📦 درخواست‌های اخیر شما:\n"]

    for order in orders:
        lines.append(
            f"شماره: {order['id']}\n"
            f"شرح: {order['description']}\n"
            f"وضعیت: {order['status']}\n"
            f"تاریخ: {order['created_at'][:10]}\n"
            "--------------------"
        )

    await update.message.reply_text(
        "\n".join(lines),
        reply_markup=MENU,
    )


# ==================== PAYMENT INFO ====================

async def payment_info(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "💳 اطلاعات نمایشی پرداخت\n\n"
        f"{PAYMENT_INFO}\n\n"
        "این پیام فقط متن تنظیم‌شده در هاست را نمایش می‌دهد. "
        "ربات تراکنش بانکی را دریافت یا تأیید نمی‌کند.",
        reply_markup=MENU,
    )


# ==================== SUPPORT ====================

async def support_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["waiting_support"] = True

    await update.message.reply_text(
        "💬 پیام خود را ارسال کن.\n"
        "برای لغو /cancel را بزن.",
        reply_markup=MENU,
    )


async def save_support(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return

    user = update.effective_user
    message = (update.message.text or "").strip()

    if not context.user_data.get("waiting_support"):
        return

    if not message:
        await update.message.reply_text("پیام خالی است.")
        return

    if len(message) > 3000:
        await update.message.reply_text(
            "پیام بیش از حد طولانی است."
        )
        return

    context.user_data.pop("waiting_support", None)

    with connect_db() as conn:
        conn.execute("""
            INSERT INTO support (user_id, message, created_at)
            VALUES (?, ?, ?)
        """, (user.id, message, now()))

    if ADMIN_ID is None:
        await update.message.reply_text(
            "شناسه مدیر تنظیم نشده است.",
            reply_markup=MENU,
        )
        return

    try:
        await context.bot.send_message(
            ADMIN_ID,
            "💬 پیام پشتیبانی\n\n"
            f"کاربر: {user.id}\n"
            f"نام: {user.full_name}\n"
            f"پیام: {message}\n\n"
            f"پاسخ:\n/reply {user.id} متن پاسخ",
        )

        await update.message.reply_text(
            "پیام برای مدیر ارسال شد.",
            reply_markup=MENU,
        )

    except Exception:
        logger.exception("Support forwarding failed")

        await update.message.reply_text(
            "ارسال پیام ناموفق بود.",
            reply_markup=MENU,
        )


# ==================== ADMIN ====================

async def admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user

    if not user or not is_admin(user.id):
        await update.message.reply_text("دسترسی مجاز نیست.")
        return

    users, orders, pending = get_stats()

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "📋 درخواست‌های در انتظار",
                callback_data="admin_pending",
            )
        ]
    ])

    await update.message.reply_text(
        "⚙️ پنل مدیریت\n\n"
        f"کاربران: {users}\n"
        f"کل درخواست‌ها: {orders}\n"
        f"در انتظار بررسی: {pending}",
        reply_markup=keyboard,
    )


async def pending_orders(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query

    if not query:
        return

    if not is_admin(query.from_user.id):
        await query.answer("دسترسی مجاز نیست.", show_alert=True)
        return

    await query.answer()

    with connect_db() as conn:
        rows = conn.execute("""
            SELECT * FROM orders
            WHERE status = 'pending'
            ORDER BY id DESC
            LIMIT 15
        """).fetchall()

    if not rows:
        await query.edit_message_text(
            "درخواستی در انتظار بررسی نیست."
        )
        return

    for order in rows:
        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton(
                    "بستن درخواست",
                    callback_data=f"close_{order['id']}",
                )
            ]
        ])

        await context.bot.send_message(
            query.message.chat_id,
            f"درخواست: {order['id']}\n"
            f"کاربر: {order['user_id']}\n"
            f"شرح: {order['description']}",
            reply_markup=keyboard,
        )

    await query.edit_message_text(
        "فهرست درخواست‌های در انتظار ارسال شد."
    )


async def admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query

    if not query:
        return

    if not is_admin(query.from_user.id):
        await query.answer("دسترسی مجاز نیست.", show_alert=True)
        return

    await query.answer()

    if query.data == "admin_pending":
        await pending_orders(update, context)
        return

    if query.data.startswith("close_"):
        try:
            order_id = int(query.data.split("_", 1)[1])
        except ValueError:
            await query.edit_message_text("شناسه درخواست نامعتبر است.")
            return

        if update_order(order_id, "closed"):
            order = get_order(order_id)

            await query.edit_message_text(
                f"درخواست {order_id} بسته شد."
            )

            if order:
                try:
                    await context.bot.send_message(
                        order["user_id"],
                        f"وضعیت درخواست شماره {order_id} به بسته‌شده تغییر کرد.",
                    )
                except Exception:
                    logger.exception("User notification failed")
        else:
            await query.edit_message_text(
                "درخواست پیدا نشد."
            )


# ==================== ADMIN REPLY ====================

async def admin_reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user

    if not user or not is_admin(user.id):
        await update.message.reply_text("دسترسی مجاز نیست.")
        return

    if len(context.args) < 2:
        await update.message.reply_text(
            "روش استفاده:\n/reply شناسه_کاربر متن پاسخ"
        )
        return

    try:
        target_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("شناسه کاربر نامعتبر است.")
        return

    message = " ".join(context.args[1:]).strip()

    try:
        await context.bot.send_message(
            target_id,
            f"💬 پاسخ پشتیبانی:\n\n{message}",
        )

        await update.message.reply_text("پاسخ ارسال شد.")

    except Exception:
        logger.exception("Admin reply failed")
        await update.message.reply_text("ارسال پاسخ ناموفق بود.")


# ==================== HELP ====================

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "ℹ️ راهنمای Mahan Cloud\n\n"
        "👤 حساب کاربری: نمایش مشخصات\n"
        "🛒 ثبت سفارش: ثبت درخواست\n"
        "📦 سفارش‌های من: نمایش درخواست‌ها\n"
        "💳 اطلاعات پرداخت: نمایش متن تنظیم‌شده\n"
        "💬 پشتیبانی: ارسال پیام به مدیر\n\n"
        "مدیر:\n"
        "/admin - پنل مدیریت\n"
        "/reply شناسه متن - پاسخ به کاربر\n"
        "/cancel - لغو عملیات",
        reply_markup=MENU,
    )


# ==================== CANCEL ====================

async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("waiting_order", None)
    context.user_data.pop("waiting_support", None)

    await update.message.reply_text(
        "عملیات لغو شد.",
        reply_markup=MENU,
    )


# ==================== TEXT ROUTER ====================

async def text_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return

    text = (update.message.text or "").strip()
    user = update.effective_user

    save_user(user)

    if context.user_data.get("waiting_order"):
        await save_order(update, context)
        return

    if context.user_data.get("waiting_support"):
        await save_support(update, context)
        return

    if text == "👤 حساب کاربری":
        await profile(update, context)

    elif text == "🛒 ثبت سفارش":
        await order_start(update, context)

    elif text == "📦 سفارش‌های من":
        await my_orders(update, context)

    elif text == "💳 اطلاعات پرداخت":
        await payment_info(update, context)

    elif text == "💬 پشتیبانی":
        await support_start(update, context)

    elif text == "ℹ️ راهنما":
        await help_command(update, context)

    elif text == "🏠 منوی اصلی":
        context.user_data.clear()
        await update.message.reply_text(
            main_menu_text(),
            reply_markup=MENU,
        )

    else:
        await update.message.reply_text(
            "از دکمه‌های منو استفاده کن.",
            reply_markup=MENU,
        )


# ==================== ERROR HANDLER ====================

async def error_handler(update, context):
    logger.error(
        "Unhandled exception",
        exc_info=context.error,
    )


# ==================== MAIN ====================

def main():
    if not TOKEN:
        raise RuntimeError(
            "Bot token is missing. Set TELEGRAM_BOT_TOKEN in environment variables."
        )

    init_db()

    app = Application.builder().token(TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CommandHandler("admin", admin_panel))
    app.add_handler(CommandHandler("reply", admin_reply))

    app.add_handler(
        CallbackQueryHandler(
            admin_callback,
            pattern=r"^(admin_pending|close_\d+)$",
        )
    )

    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            text_router,
        )
    )

    app.add_error_handler(error_handler)

    logger.info("Mahan Cloud bot started.")

    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
    
