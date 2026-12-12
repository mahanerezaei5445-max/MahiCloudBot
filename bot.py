import os
import logging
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

logging.basicConfig(level=logging.INFO)

TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
PAYMENT_INFO = os.getenv(
    "PAYMENT_INFO",
    "اطلاعات پرداخت را از پشتیبانی دریافت کنید."
)

SUPPORT = "https://t.me/Mahighermez01"
PRICE_PER_GB = 15000

MENU = ReplyKeyboardMarkup(
    [
        ["🛒 خرید سرویس", "📦 سرویس‌های من"],
        ["💰 کیف پول", "👤 پروفایل"],
        ["🎧 پشتیبانی", "ℹ️ راهنما"],
    ],
    resize_keyboard=True
)

orders = {}
next_order_id = 1


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text(
        "🌟 به MahiCloud خوش آمدید!\n\n"
        "برای استفاده از خدمات، یکی از گزینه‌های منو را انتخاب کنید.",
        reply_markup=MENU
    )


async def support(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🎧 به پشتیبانی MahiCloud خوش آمدید!\n\n"
        "برای پیگیری سفارش، مشکلات پرداخت یا دریافت راهنمایی "
        "از طریق لینک زیر با ما در ارتباط باشید.\n\n"
        f"📩 پشتیبانی:\n{SUPPORT}\n\n"
        "❤️ ممنون از اعتماد شما"
    )


async def buy(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["state"] = "waiting_gb"
    await update.message.reply_text(
        "🛒 خرید سرویس MahiCloud\n\n"
        "حجم موردنظر خود را از ۱ تا ۵۰ گیگابایت وارد کنید.\n\n"
        "💰 قیمت هر گیگابایت: ۱۵,۰۰۰ تومان\n"
        "♾ مدت اعتبار: نامحدود"
    )


async def my_services(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "📦 سرویس‌های من\n\n"
        "در حال حاضر اطلاعات سرویس فعالی برای نمایش وجود ندارد."
    )


async def wallet(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "💰 کیف پول\n\n"
        "موجودی کیف پول شما در حال حاضر قابل نمایش نیست."
    )


async def profile(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    await update.message.reply_text(
        "👤 پروفایل شما\n\n"
        f"نام: {user.first_name}\n"
        f"شناسه کاربری: {user.id}\n"
        f"نام کاربری: @{user.username or 'ندارد'}"
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "ℹ️ راهنمای MahiCloud\n\n"
        "/start - شروع ربات\n"
        "/buy - خرید سرویس\n"
        "/myservis - سرویس‌های من\n"
        "/wallet - کیف پول\n"
        "/profile - پروفایل\n"
        "/support - پشتیبانی\n"
        "/help - راهنما"
    )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global next_order_id

    text = update.message.text

    if text in ("🛒 خرید سرویس", "خرید سرویس"):
        await buy(update, context)
        return

    if text in ("📦 سرویس‌های من", "سرویس‌های من"):
        await my_services(update, context)
        return

    if text in ("💰 کیف پول", "کیف پول"):
        await wallet(update, context)
        return

    if text in ("👤 پروفایل", "پروفایل"):
        await profile(update, context)
        return

    if text in ("🎧 پشتیبانی", "پشتیبانی"):
        await support(update, context)
        return

    if text in ("ℹ️ راهنما", "راهنما"):
        await help_command(update, context)
        return

    if context.user_data.get("state") == "waiting_gb":
        try:
            gb = int(text)
        except ValueError:
            await update.message.reply_text("لطفاً فقط یک عدد وارد کنید.")
            return

        if gb < 1 or gb > 50:
            await update.message.reply_text(
                "حجم باید بین ۱ تا ۵۰ گیگابایت باشد."
            )
            return

        order_id = next_order_id
        next_order_id += 1
        amount = gb * PRICE_PER_GB

        orders[order_id] = {
            "user_id": update.effective_user.id,
            "gb": gb,
            "amount": amount,
            "status": "waiting_receipt",
        }

        context.user_data["order_id"] = order_id
        context.user_data["state"] = "waiting_receipt"

        await update.message.reply_text(
            f"🧾 فاکتور خرید شما\n\n"
            f"حجم: {gb} گیگابایت\n"
            f"مبلغ: {amount:,} تومان\n"
            f"اعتبار: نامحدود\n\n"
            f"💳 اطلاعات پرداخت:\n{PAYMENT_INFO}\n\n"
            "پس از پرداخت، تصویر یا فایل رسید را همین‌جا ارسال کنید."
        )
        return

    await update.message.reply_text(
        "لطفاً یکی از گزینه‌های منو را انتخاب کنید.",
        reply_markup=MENU
    )


async def receive_receipt(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    order_id = context.user_data.get("order_id")

    if context.user_data.get("state") != "waiting_receipt" or not order_id:
        await update.message.reply_text(
            "برای ارسال رسید، ابتدا خرید سرویس را انجام دهید."
        )
        return

    if ADMIN_ID == 0:
        await update.message.reply_text(
            "پشتیبانی هنوز تنظیم نشده است. لطفاً با پشتیبانی تماس بگیرید."
        )
        return

    order = orders.get(order_id)
    if not order:
        await update.message.reply_text(
            "سفارش پیدا نشد. لطفاً دوباره خرید را شروع کنید."
        )
        return

    await context.bot.forward_message(
        chat_id=ADMIN_ID,
        from_chat_id=update.effective_chat.id,
        message_id=update.message.message_id
    )

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "✅ تأیید پرداخت",
                callback_data=f"approve:{order_id}"
            ),
            InlineKeyboardButton(
                "❌ رد پرداخت",
                callback_data=f"reject:{order_id}"
            )
        ]
    ])

    await context.bot.send_message(
        chat_id=ADMIN_ID,
        text=(
            f"🧾 رسید سفارش شماره {order_id}\n"
            f"کاربر: {order['user_id']}\n"
            f"حجم: {order['gb']} GB\n"
            f"مبلغ: {order['amount']:,} تومان"
        ),
        reply_markup=keyboard
    )

    context.user_data["state"] = None

    await update.message.reply_text(
        "✅ رسید پرداخت شما با موفقیت دریافت شد و برای بررسی "
        "به واحد پشتیبانی MahiCloud ارسال گردید.\n\n"
        "⏳ لطفاً تا زمان تأیید پرداخت منتظر بمانید. "
        "نتیجه بررسی از طریق ربات به شما اطلاع داده خواهد شد.",
        reply_markup=MENU
    )


async def admin_decision(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query
    await query.answer()

    if query.from_user.id != ADMIN_ID:
        await query.edit_message_text("⛔ شما اجازه انجام این کار را ندارید.")
        return

    action, order_id_text = query.data.split(":")
    order_id = int(order_id_text)
    order = orders.get(order_id)

    if not order:
        await query.edit_message_text("این سفارش پیدا نشد.")
        return

    if order["status"] != "waiting_receipt":
        await query.edit_message_text("این سفارش قبلاً بررسی شده است.")
        return

    if action == "approve":
        order["status"] = "approved"
        message = (
            "✅ پرداخت شما توسط پشتیبانی تأیید شد.\n"
            "برای دریافت سرویس با پشتیبانی در ارتباط باشید."
        )
        result = "✅ پرداخت تأیید شد."
    else:
        order["status"] = "rejected"
        message = (
            "❌ پرداخت شما تأیید نشد.\n"
            "لطفاً برای پیگیری با پشتیبانی تماس بگیرید."
        )
        result = "❌ پرداخت رد شد."

    await context.bot.send_message(
        chat_id=order["user_id"],
        text=message
    )
    await query.edit_message_text(result)


async def main():
    if not TOKEN:
        raise RuntimeError("BOT_TOKEN تنظیم نشده است.")

    if ADMIN_ID == 0:
        raise RuntimeError("ADMIN_ID تنظیم نشده است.")

    app = Application.builder().token(TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("buy", buy))
    app.add_handler(CommandHandler("myservis", my_services))
    app.add_handler(CommandHandler("wallet", wallet))
    app.add_handler(CommandHandler("profile", profile))
    app.add_handler(CommandHandler("support", support))
    app.add_handler(CommandHandler("help", help_command))

    app.add_handler(CallbackQueryHandler(admin_decision))

    app.add_handler(
        MessageHandler(
            filters.PHOTO | filters.Document.ALL,
            receive_receipt
        )
    )

    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text)
    )

    print("MahiCloud bot is running...")
    app.run_polling()


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
    
