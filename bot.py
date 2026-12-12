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

TOKEN = (
    os.getenv("BOT_TOKEN")
    or os.getenv("TELEGRAM_BOT_TOKEN")
    or os.getenv("TELEGRAM_TOKEN")
    or os.getenv("TOKEN")
)

ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
PAYMENT_INFO = os.getenv(
    "PAYMENT_INFO",
    "اطلاعات پرداخت هنوز تنظیم نشده است."
)

PRICE_PER_GB = 15000
orders = {}
services = {}
order_number = 1000

MENU = [
    ["🛒 خرید سرویس | Buy Service"],
    ["📦 سرویس‌های من | My Services"],
    ["💰 کیف پول | Wallet", "👤 پروفایل | Profile"],
    ["🆘 پشتیبانی | Support", "ℹ️ راهنما | Help"],
]

keyboard = ReplyKeyboardMarkup(
    MENU,
    resize_keyboard=True
)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text(
        "به MahiCloud خوش آمدید 🌐\n"
        "Welcome to MahiCloud!\n\n"
        "از منوی زیر یک گزینه انتخاب کنید.",
        reply_markup=keyboard
    )


async def buy(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["mode"] = "amount"
    await update.message.reply_text(
        "حجم سرویس را به گیگابایت وارد کنید.\n"
        "حداقل 1 و حداکثر 50 گیگابایت.\n\n"
        "قیمت هر گیگابایت: ۱۵,۰۰۰ تومان"
    )


async def handle_text(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    global order_number

    text = update.message.text
    user = update.effective_user
    mode = context.user_data.get("mode")

    if text in ["🛒 خرید سرویس | Buy Service", "/buy"]:
        await buy(update, context)
        return

    if text in ["📦 سرویس‌های من | My Services", "/myservis"]:
        user_services = services.get(user.id, [])
        if not user_services:
            await update.message.reply_text(
                "هنوز سرویسی خریداری نکرده‌اید."
            )
        else:
            for service in user_services:
                await update.message.reply_text(service)
        return

    if text in ["💰 کیف پول | Wallet", "/wallet"]:
        await update.message.reply_text(
            "موجودی کیف پول شما: ۰ تومان"
        )
        return

    if text in ["👤 پروفایل | Profile", "/profile"]:
        await update.message.reply_text(
            f"نام: {user.full_name}\n"
            f"شناسه کاربری: {user.id}"
        )
        return

    if text in ["🆘 پشتیبانی | Support", "/support"]:
        context.user_data["mode"] = "support"
        await update.message.reply_text(
            "پیام خود را برای پشتیبانی ارسال کنید."
        )
        return

    if text in ["ℹ️ راهنما | Help", "/help"]:
        await update.message.reply_text(
            "برای خرید سرویس گزینه خرید سرویس را بزنید.\n"
            "برای مشاهده سرویس‌ها گزینه سرویس‌های من را بزنید.\n"
            "برای ارتباط با پشتیبانی از گزینه پشتیبانی استفاده کنید."
        )
        return

    if mode == "support":
        if ADMIN_ID:
            await context.bot.send_message(
                ADMIN_ID,
                f"پیام پشتیبانی از {user.full_name}\n"
                f"شناسه: {user.id}\n\n{text}"
            )
            await update.message.reply_text(
                "پیام شما برای پشتیبانی ارسال شد."
            )
        else:
            await update.message.reply_text(
                "پشتیبانی هنوز تنظیم نشده است."
            )
        context.user_data.pop("mode", None)
        return

    if mode == "amount":
        try:
            amount = int(text)
        except ValueError:
            await update.message.reply_text(
                "لطفاً فقط عدد وارد کنید."
            )
            return

        if amount < 1 or amount > 50:
            await update.message.reply_text(
                "حجم باید بین ۱ تا ۵۰ گیگابایت باشد."
            )
            return

        order_number += 1
        total = amount * PRICE_PER_GB

        context.user_data["order"] = {
            "id": order_number,
            "amount": amount,
            "total": total,
        }
        context.user_data["mode"] = "receipt"

        await update.message.reply_text(
            f"فاکتور خرید شما:\n\n"
            f"حجم: {amount} گیگابایت\n"
            f"قیمت هر گیگ: {PRICE_PER_GB:,} تومان\n"
            f"مبلغ کل: {total:,} تومان\n"
            f"مدت اعتبار: نامحدود\n"
            f"تعداد کاربران: نامحدود\n\n"
            f"اطلاعات پرداخت:\n{PAYMENT_INFO}\n\n"
            "پس از پرداخت، تصویر یا فایل رسید را ارسال کنید."
        )
        return

    await update.message.reply_text(
        "لطفاً از منوی ربات یک گزینه انتخاب کنید.",
        reply_markup=keyboard
    )


async def receive_receipt(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    user = update.effective_user

    if context.user_data.get("mode") != "receipt":
        return

    if not ADMIN_ID:
        await update.message.reply_text(
            "تنظیمات مدیر کامل نیست."
        )
        return

    order = context.user_data.get("order")
    if not order:
        await update.message.reply_text(
            "فاکتور فعالی پیدا نشد. دوباره خرید کنید."
        )
        return

    order_id = order["id"]
    orders[order_id] = {
        "user_id": user.id,
        "amount": order["amount"],
        "total": order["total"],
    }

    await context.bot.forward_message(
        chat_id=ADMIN_ID,
        from_chat_id=update.effective_chat.id,
        message_id=update.message.message_id
    )

    buttons = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "✅ تأیید پرداخت",
                callback_data=f"approve_{order_id}"
            ),
            InlineKeyboardButton(
                "❌ رد پرداخت",
                callback_data=f"reject_{order_id}"
            )
        ]
    ])

    await context.bot.send_message(
        ADMIN_ID,
        f"رسید سفارش شماره {order_id}\n"
        f"کاربر: {user.full_name}\n"
        f"شناسه: {user.id}\n"
        f"حجم: {order['amount']} گیگابایت\n"
        f"مبلغ: {order['total']:,} تومان",
        reply_markup=buttons
    )

    await update.message.reply_text(
        "رسید شما دریافت شد و برای بررسی به پشتیبانی ارسال گردید.\n"
        "لطفاً منتظر تأیید مدیر بمانید."
    )

    context.user_data.pop("mode", None)
    context.user_data.pop("order", None)


async def admin_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query
    await query.answer()

    if query.from_user.id != ADMIN_ID:
        await query.edit_message_text(
            "شما اجازه انجام این کار را ندارید."
        )
        return

    action, order_id_text = query.data.split("_", 1)
    order_id = int(order_id_text)
    order = orders.get(order_id)

    if not order:
        await query.edit_message_text(
            "این سفارش پیدا نشد."
        )
        return

    user_id = order["user_id"]

    if action == "approve":
        service_text = (
            f"سرویس {order['amount']} گیگابایتی شما تأیید شد.\n"
            "مدت اعتبار: نامحدود"
        )
        services.setdefault(user_id, []).append(service_text)

        await context.bot.send_message(
            user_id,
            "✅ پرداخت شما توسط مدیر تأیید شد.\n"
            "سرویس شما ثبت شد."
        )

        await query.edit_message_text(
            f"سفارش {order_id} تأیید شد."
        )

    elif action == "reject":
        await context.bot.send_message(
            user_id,
            "❌ رسید پرداخت شما تأیید نشد.\n"
            "برای راهنمایی با پشتیبانی تماس بگیرید."
        )

        await query.edit_message_text(
            f"سفارش {order_id} رد شد."
        )

    orders.pop(order_id, None)


def main():
    if not TOKEN:
        raise RuntimeError("توکن ربات تنظیم نشده است.")

    app = Application.builder().token(TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("buy", buy))
    app.add_handler(CommandHandler("myservis", handle_text))
    app.add_handler(CommandHandler("wallet", handle_text))
    app.add_handler(CommandHandler("profile", handle_text))
    app.add_handler(CommandHandler("support", handle_text))
    app.add_handler(CommandHandler("help", handle_text))

    app.add_handler(
        CallbackQueryHandler(admin_callback)
    )

    app.add_handler(
        MessageHandler(
            filters.PHOTO | filters.Document.ALL,
            receive_receipt
        )
    )

    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            handle_text
        )
    )

    app.run_polling()


if __name__ == "__main__":
    main()
