import os
import logging
from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup,
    ReplyKeyboardMarkup
)
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, ContextTypes, filters
)

TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
PRICE = 15000
PAYMENT_INFO = os.getenv("PAYMENT_INFO", "اطلاعات پرداخت هنوز تنظیم نشده است.")

logging.basicConfig(level=logging.INFO)

orders = {}

def menu():
    return ReplyKeyboardMarkup([
        ["🛒 خرید سرویس", "📦 سرویس‌های من"],
        ["💰 کیف پول", "👤 پروفایل"],
        ["🎧 پشتیبانی", "🌐 زبان / Language"],
        ["❓ راهنما"]
    ], resize_keyboard=True)

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "به MahiCloudXBot خوش آمدید 🌟\n"
        "Welcome to MahiCloudXBot!",
        reply_markup=menu()
    )

async def buy(update: Update, context: ContextTypes.DEFAULT_TYPE):
    buttons = [
        [InlineKeyboardButton(f"{i} گیگ", callback_data=f"vol:{i}")
         for i in range(1, 6)],
        [InlineKeyboardButton(f"{i} گیگ", callback_data=f"vol:{i}")
         for i in range(6, 11)],
        [InlineKeyboardButton(f"{i} گیگ", callback_data=f"vol:{i}")
         for i in range(20, 51, 10)]
    ]
    await update.message.reply_text(
        "🛍 حجم موردنظر را انتخاب کن:",
        reply_markup=InlineKeyboardMarkup(buttons)
    )

async def volume(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    amount = int(query.data.split(":")[1])
    user_id = query.from_user.id
    total = amount * PRICE

    orders[user_id] = {"volume": amount, "total": total}

    await query.message.reply_text(
        f"🛍 فاکتور خرید\n\n"
        f"🔸 حجم: {amount} گیگابایت\n"
        f"🔹 زمان: نامحدود\n"
        f"👥 محدودیت کاربر: بدون محدودیت\n"
        f"💱 مبلغ: {total:,} تومان\n\n"
        f"💸 هر گیگ: {PRICE:,} تومان\n\n"
        f"💳 اطلاعات پرداخت:\n{PAYMENT_INFO}\n\n"
        "پس از پرداخت، عکس یا فایل رسید را ارسال کن."
    )

async def receipt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id

    if user_id not in orders:
        return

    order = orders[user_id]
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ تأیید", callback_data=f"ok:{user_id}"),
        InlineKeyboardButton("❌ رد", callback_data=f"no:{user_id}")
    ]])

    caption = (
        "🧾 رسید پرداخت جدید\n"
        f"نام: {update.effective_user.full_name}\n"
        f"شناسه: {user_id}\n"
        f"حجم: {order['volume']} گیگ\n"
        f"مبلغ: {order['total']:,} تومان"
    )

    if update.message.photo:
        await context.bot.send_photo(
            ADMIN_ID, update.message.photo[-1].file_id,
            caption=caption, reply_markup=keyboard
        )
    else:
        await context.bot.send_document(
            ADMIN_ID, update.message.document.file_id,
            caption=caption, reply_markup=keyboard
        )

    await update.message.reply_text("رسید برای مدیر ارسال شد. منتظر بررسی باش.")

async def review(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if query.from_user.id != ADMIN_ID:
        await query.answer("اجازه دسترسی نداری.", show_alert=True)
        return

    action, user = query.data.split(":")
    user_id = int(user)

    if user_id not in orders:
        await query.message.reply_text("این سفارش پیدا نشد.")
        return

    if action == "ok":
        await context.bot.send_message(
            user_id,
            "✅ پرداختت توسط مدیر تأیید شد.\n"
            "تحویل سرویس خودکار هنوز فعال نشده است."
        )
        await query.message.reply_text("پرداخت تأیید شد.")
    else:
        await context.bot.send_message(
            user_id, "❌ پرداخت تأیید نشد. با پشتیبانی تماس بگیر."
        )
        await query.message.reply_text("پرداخت رد شد.")

    orders.pop(user_id, None)

async def buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text

    if text in ("🛒 خرید سرویس", "/buy"):
        await buy(update, context)
    elif text == "📦 سرویس‌های من":
        await update.message.reply_text("هنوز سرویسی ثبت نشده است.")
    elif text == "💰 کیف پول":
        await update.message.reply_text("موجودی کیف پول: ۰ تومان")
    elif text == "👤 پروفایل":
        await update.message.reply_text(
            f"شناسه شما: {update.effective_user.id}"
        )
    elif text == "🎧 پشتیبانی":
        await update.message.reply_text("برای پشتیبانی به مدیر پیام بده.")
    elif text == "🌐 زبان / Language":
        await update.message.reply_text("نسخه فارسی و انگلیسی در حال آماده‌سازی است.")
    elif text == "❓ راهنما":
        await update.message.reply_text("برای خرید، روی خرید سرویس بزن.")

def main():
    if not TOKEN or not ADMIN_ID:
        raise RuntimeError("BOT_TOKEN و ADMIN_ID باید تنظیم شوند.")

    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("buy", buy))
    app.add_handler(CallbackQueryHandler(volume, pattern=r"^vol:"))
    app.add_handler(CallbackQueryHandler(review, pattern=r"^(ok|no):"))
    app.add_handler(MessageHandler(
        filters.PHOTO | filters.Document.ALL, receipt
    ))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, buttons))
    app.run_polling()

if __name__ == "__main__":
    main()
