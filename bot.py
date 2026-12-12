import os
import json
import uuid
import logging
import sqlite3
from datetime import datetime, timezone
from contextlib import contextmanager

import httpx
from telegram import Update, ReplyKeyboardMarkup, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    ContextTypes, filters,
)

# ======================== CONFIG ========================
BOT_TOKEN = (os.getenv('BOT_TOKEN') or os.getenv('TELEGRAM_BOT_TOKEN') or '').strip()
ADMIN_IDS = {int(x.strip()) for x in os.getenv('ADMIN_IDS', os.getenv('ADMIN_ID', '')).split(',') if x.strip().isdigit()}
PANEL_BASE_URL = os.getenv('PANEL_BASE_URL', 'https://panel.nyxcraft.ir/api/v1').strip().rstrip('/')
PANEL_API_TOKEN = (os.getenv('PANEL_API_TOKEN') or '').strip()
DB_PATH = os.getenv('DB_PATH', 'mahi_cloud.db')
PAYMENT_CARD = os.getenv('PAYMENT_CARD', '').strip()
PAYMENT_NAME = os.getenv('PAYMENT_NAME', '').strip()
PAYMENT_NOTE = os.getenv('PAYMENT_NOTE', 'پس از واریز، تصویر رسید را همین‌جا ارسال کنید.').strip()
try:
    PLAN_PRICES = {int(k): int(v) for k, v in json.loads(os.getenv('PLAN_PRICES', '{}')).items()}
except Exception:
    PLAN_PRICES = {}

if not BOT_TOKEN:
    raise RuntimeError('BOT_TOKEN تنظیم نشده است.')
if not ADMIN_IDS:
    raise RuntimeError('ADMIN_IDS تنظیم نشده است؛ شناسه عددی مدیر را وارد کنید.')
if not PANEL_API_TOKEN:
    raise RuntimeError('PANEL_API_TOKEN تنظیم نشده است؛ توکن API پنل را در متغیر محیطی قرار دهید.')

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger('mahi-cloud')

BTN_BUY = '🛒 خرید VPN'
BTN_ACCOUNT = '👤 سرویس‌های من'
BTN_SUPPORT = '🎧 پشتیبانی'
BTN_HELP = '📖 راهنما'
BTN_CANCEL = '❌ لغو'
KEYBOARD = ReplyKeyboardMarkup(
    [[BTN_BUY, BTN_ACCOUNT], [BTN_SUPPORT, BTN_HELP], [BTN_CANCEL]],
    resize_keyboard=True,
)

# ======================== DATABASE ========================
@contextmanager
def db_conn():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with db_conn() as db:
        db.execute('''CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            plan_id INTEGER NOT NULL,
            plan_name TEXT NOT NULL,
            amount INTEGER NOT NULL,
            username TEXT NOT NULL,
            receipt_file_id TEXT,
            status TEXT NOT NULL DEFAULT 'awaiting_receipt',
            panel_user_id INTEGER,
            subscription_url TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )''')
        db.execute('CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id)')


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def create_order(user_id, plan_id, plan_name, amount, username):
    with db_conn() as db:
        cur = db.execute('''INSERT INTO orders(user_id, plan_id, plan_name, amount, username, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 'awaiting_receipt', ?, ?)''',
            (user_id, plan_id, plan_name, amount, username, now(), now()))
        return cur.lastrowid


def get_order(order_id):
    with db_conn() as db:
        return db.execute('SELECT * FROM orders WHERE id=?', (order_id,)).fetchone()


def set_receipt(order_id, file_id):
    with db_conn() as db:
        db.execute("UPDATE orders SET receipt_file_id=?, status='pending_review', updated_at=? WHERE id=? AND status='awaiting_receipt'", (file_id, now(), order_id))


def claim_order(order_id):
    with db_conn() as db:
        cur = db.execute("UPDATE orders SET status='processing', updated_at=? WHERE id=? AND status='pending_review'", (now(), order_id))
        return cur.rowcount == 1


def finish_order(order_id, status, panel_user_id=None, subscription_url=None):
    with db_conn() as db:
        db.execute('UPDATE orders SET status=?, panel_user_id=?, subscription_url=?, updated_at=? WHERE id=?',
                   (status, panel_user_id, subscription_url, now(), order_id))

# ======================== PANEL API ========================
class PanelAPIError(Exception):
    pass


async def panel_request(method, path, *, payload=None, idempotency_key=None, params=None):
    headers = {'Authorization': f'Bearer {PANEL_API_TOKEN}', 'Accept': 'application/json'}
    if payload is not None:
        headers['Content-Type'] = 'application/json'
    if idempotency_key:
        headers['Idempotency-Key'] = idempotency_key
    url = f'{PANEL_BASE_URL}/{path.lstrip("/")}'
    try:
        async with httpx.AsyncClient(timeout=25) as client:
            response = await client.request(method, url, headers=headers, json=payload, params=params)
    except httpx.HTTPError as exc:
        raise PanelAPIError(f'ارتباط با پنل برقرار نشد: {exc}') from exc
    if response.status_code >= 400:
        try:
            detail = response.json()
        except Exception:
            detail = response.text[:500]
        raise PanelAPIError(f'خطای پنل ({response.status_code}): {detail}')
    if not response.content:
        return {}
    try:
        return response.json()
    except ValueError:
        return {'raw': response.text}


async def fetch_plans():
    result = await panel_request('GET', '/plans', params={'limit': 100})
    if isinstance(result, dict):
        return result.get('items', [])
    if isinstance(result, list):
        return result
    return []


def plan_title(plan):
    return str(plan.get('name') or plan.get('title') or plan.get('remark') or f"پلن {plan.get('id')}")


def plan_description(plan):
    bits = []
    volume = plan.get('volume')
    duration = plan.get('duration')
    if isinstance(volume, (int, float)) and volume > 0:
        bits.append(f"حجم: {volume / (1024**3):g} گیگابایت")
    if isinstance(duration, (int, float)) and duration > 0:
        days = max(1, round(duration / 86400))
        bits.append(f"مدت: {days} روز")
    if plan.get('ipLimit'):
        bits.append(f"محدودیت IP: {plan['ipLimit']}")
    return ' | '.join(bits) or 'جزئیات طبق پلن پنل'


async def create_panel_user(order):
    payload = {
        'name': order['username'],
        'planId': int(order['plan_id']),
        'contact': {'telegram_id': str(order['user_id'])},
        'desc': f"Telegram order #{order['id']} | Mahi Cloud",
        'enable': True,
    }
    result = await panel_request('POST', '/users', payload=payload, idempotency_key=f'mahi-order-{order["id"]}')
    user_id = result.get('id') if isinstance(result, dict) else None
    sub_url = result.get('subUrl') if isinstance(result, dict) else None
    if user_id and not sub_url:
        try:
            links = await panel_request('GET', f'/users/{user_id}/links')
            if isinstance(links, dict):
                sub_url = links.get('subUrl') or links.get('url')
                if not sub_url and isinstance(links.get('items'), list) and links['items']:
                    sub_url = links['items'][0].get('url') or links['items'][0].get('link')
            elif isinstance(links, list) and links:
                sub_url = links[0].get('url') or links[0].get('link')
        except PanelAPIError:
            log.exception('Could not fetch links for panel user %s', user_id)
    return user_id, sub_url, result

# ======================== USER FLOWS ========================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text(
        'سلام 👋 به فروشگاه ماهان کلاد خوش آمدید.\nبرای خرید سرویس از دکمه خرید VPN استفاده کنید.',
        reply_markup=KEYBOARD,
    )


async def show_plans(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    await msg.reply_text('در حال دریافت پلن‌های فعال از پنل...')
    try:
        plans = await fetch_plans()
    except PanelAPIError as exc:
        await msg.reply_text(f'❌ دریافت پلن‌ها ناموفق بود.\n{exc}')
        return
    available = [p for p in plans if p.get('id') is not None and int(p['id']) in PLAN_PRICES]
    if not available:
        await msg.reply_text('فعلاً پلن قابل فروش تنظیم نشده است. مدیر باید PLAN_PRICES را برای شناسه پلن‌ها تنظیم کند.')
        return
    rows = []
    for plan in available:
        pid = int(plan['id'])
        title = plan_title(plan)
        price = PLAN_PRICES[pid]
        rows.append([InlineKeyboardButton(f'{title} — {price:,} تومان', callback_data=f'buy:{pid}')])
    await msg.reply_text('یکی از پلن‌های زیر را انتخاب کنید:', reply_markup=InlineKeyboardMarkup(rows))


async def begin_buy(update: Update, context: ContextTypes.DEFAULT_TYPE, plan_id: int):
    try:
        plans = await fetch_plans()
        plan = next((p for p in plans if int(p.get('id', -1)) == plan_id), None)
    except (PanelAPIError, ValueError) as exc:
        await update.callback_query.message.reply_text(f'خطا در دریافت پلن: {exc}')
        return
    if not plan or plan_id not in PLAN_PRICES:
        await update.callback_query.message.reply_text('این پلن در حال حاضر قابل خرید نیست.')
        return
    context.user_data['buy_plan'] = {'id': plan_id, 'name': plan_title(plan), 'amount': PLAN_PRICES[plan_id]}
    context.user_data['state'] = 'waiting_username'
    await update.callback_query.message.reply_text(
        'برای ساخت سرویس، یک نام کاربری انگلیسی بفرستید (فقط حروف، عدد، نقطه، خط تیره و زیرخط؛ ۳ تا ۳۲ کاراکتر).'
    )


async def process_username(update: Update, context: ContextTypes.DEFAULT_TYPE):
    username = update.message.text.strip()
    if not (3 <= len(username) <= 32 and all(c.isascii() and (c.isalnum() or c in '._-') for c in username)):
        await update.message.reply_text('نام کاربری معتبر نیست. فقط حروف انگلیسی، عدد، نقطه، خط تیره و زیرخط؛ ۳ تا ۳۲ کاراکتر.')
        return
    plan = context.user_data.get('buy_plan')
    if not plan:
        context.user_data.clear()
        await update.message.reply_text('فرایند خرید منقضی شد؛ دوباره خرید VPN را بزنید.', reply_markup=KEYBOARD)
        return
    order_id = create_order(update.effective_user.id, plan['id'], plan['name'], plan['amount'], username)
    context.user_data['order_id'] = order_id
    context.user_data['state'] = 'waiting_receipt'
    card_line = f'شماره کارت: {PAYMENT_CARD}\n' if PAYMENT_CARD else 'شماره کارت هنوز توسط مدیر تنظیم نشده است.\n'
    name_line = f'به نام: {PAYMENT_NAME}\n' if PAYMENT_NAME else ''
    await update.message.reply_text(
        f'🧾 سفارش شماره {order_id} ثبت شد.\n\n'
        f'پلن: {plan["name"]}\nنام کاربری سرویس: {username}\nمبلغ: {plan["amount"]:,} تومان\n\n'
        f'{card_line}{name_line}\n{PAYMENT_NOTE}\n\n'
        'بعد از پرداخت، عکس رسید را ارسال کنید. تا بررسی مدیر، سرویس ساخته نمی‌شود.',
        reply_markup=KEYBOARD,
    )


async def process_receipt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    order_id = context.user_data.get('order_id')
    order = get_order(order_id) if order_id else None
    if not order or order['user_id'] != update.effective_user.id or order['status'] != 'awaiting_receipt':
        context.user_data.clear()
        await update.message.reply_text('سفارش فعالی برای دریافت رسید پیدا نشد.', reply_markup=KEYBOARD)
        return
    file_id = update.message.photo[-1].file_id if update.message.photo else update.message.document.file_id if update.message.document else None
    if not file_id:
        await update.message.reply_text('لطفاً تصویر رسید یا فایل تصویر را ارسال کنید.')
        return
    set_receipt(order_id, file_id)
    context.user_data.clear()
    text = (
        f'🧾 سفارش جدید برای بررسی\nشماره سفارش: {order_id}\nکاربر: {order["user_id"]}\n'
        f'نام سرویس: {order["username"]}\nپلن: {order["plan_name"]}\nمبلغ: {order["amount"]:,} تومان'
    )
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton('✅ تأیید پرداخت و ساخت سرویس', callback_data=f'approve:{order_id}'),
        InlineKeyboardButton('❌ رد سفارش', callback_data=f'reject:{order_id}'),
    ]])
    for admin_id in ADMIN_IDS:
        try:
            await context.bot.send_message(admin_id, text, reply_markup=keyboard)
            await context.bot.send_photo(admin_id, file_id, caption=f'رسید سفارش {order_id}')
        except TelegramError:
            log.exception('Failed to notify admin %s', admin_id)
    await update.message.reply_text('✅ رسید دریافت شد. پس از بررسی مدیر، سرویس به‌صورت خودکار ساخته و ارسال می‌شود.', reply_markup=KEYBOARD)


async def my_services(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    try:
        result = await panel_request('GET', '/users', params={'limit': 100, 'contact_telegram_id': str(user_id)})
    except PanelAPIError as exc:
        await update.message.reply_text(f'خطا در دریافت سرویس‌ها از پنل:\n{exc}')
        return
    items = result.get('items', []) if isinstance(result, dict) else result if isinstance(result, list) else []
    if not items:
        await update.message.reply_text('هنوز سرویسی برای حساب تلگرام شما ثبت نشده است.')
        return
    lines = ['👤 سرویس‌های شما:']
    for item in items[:20]:
        status = 'فعال' if item.get('enable', True) else 'غیرفعال'
        lines.append(f"\n• {item.get('name', 'بدون نام')} | شناسه: {item.get('id', '-')} | {status}")
        if item.get('subUrl'):
            lines.append(f"\nلینک اشتراک: {item['subUrl']}")
    await update.message.reply_text('\n'.join(lines), disable_web_page_preview=True)


async def support_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.user_data.get('state') != 'support':
        return
    user = update.effective_user
    body = update.message.text or update.message.caption or '[رسانه]'
    for admin_id in ADMIN_IDS:
        try:
            await context.bot.send_message(admin_id, f'🎧 پیام پشتیبانی\nکاربر: {user.full_name}\nشناسه: {user.id}\n\n{body[:3000]}\n\nپاسخ: /reply {user.id} متن پاسخ')
            if update.message.photo:
                await context.bot.send_photo(admin_id, update.message.photo[-1].file_id)
            elif update.message.document:
                await context.bot.send_document(admin_id, update.message.document.file_id)
        except TelegramError:
            log.exception('Support delivery failed')
    await update.message.reply_text('پیام شما برای پشتیبانی ارسال شد.')


async def reply_to_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        return
    if len(context.args) < 2 or not context.args[0].isdigit():
        await update.message.reply_text('فرمت: /reply شناسه_کاربر متن پاسخ')
        return
    target = int(context.args[0])
    text = ' '.join(context.args[1:])
    try:
        await context.bot.send_message(target, f'📩 پاسخ پشتیبانی:\n\n{text}')
        await update.message.reply_text('پاسخ ارسال شد.')
    except TelegramError as exc:
        await update.message.reply_text(f'ارسال پاسخ ناموفق بود: {exc}')

# ======================== ADMIN CALLBACKS ========================
async def callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data or ''
    if data.startswith('buy:'):
        try:
            await begin_buy(update, context, int(data.split(':', 1)[1]))
        except ValueError:
            await query.message.reply_text('شناسه پلن نامعتبر است.')
        return
    if not (data.startswith('approve:') or data.startswith('reject:')):
        return
    if query.from_user.id not in ADMIN_IDS:
        await query.answer('دسترسی ندارید.', show_alert=True)
        return
    action, raw_id = data.split(':', 1)
    if not raw_id.isdigit():
        return
    order_id = int(raw_id)
    order = get_order(order_id)
    if not order:
        await query.message.reply_text('سفارش پیدا نشد.')
        return
    if action == 'reject':
        finish_order(order_id, 'rejected')
        try:
            await context.bot.send_message(order['user_id'], f'❌ سفارش {order_id} توسط مدیر رد شد. برای پیگیری با پشتیبانی تماس بگیرید.')
        except TelegramError:
            pass
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text(f'سفارش {order_id} رد شد.')
        return
    if not claim_order(order_id):
        await query.message.reply_text('این سفارش قبلاً بررسی شده یا در حال پردازش است.')
        return
    try:
        fresh_order = get_order(order_id)
        panel_user_id, sub_url, raw = await create_panel_user(fresh_order)
        finish_order(order_id, 'completed', panel_user_id, sub_url)
        delivery = f'🎉 پرداخت سفارش {order_id} تأیید شد و سرویس شما ساخته شد.\nنام کاربری: {order["username"]}\nشناسه پنل: {panel_user_id or "ثبت شد"}'
        if sub_url:
            delivery += f'\n\n🔗 لینک اشتراک:\n{sub_url}'
        else:
            delivery += '\n\nساخت سرویس موفق بود؛ اما لینک اشتراک از پنل دریافت نشد. با پشتیبانی تماس بگیرید.'
        await context.bot.send_message(order['user_id'], delivery, disable_web_page_preview=True)
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text(f'سفارش {order_id} ساخته شد. شناسه پنل: {panel_user_id}')
    except Exception as exc:
        finish_order(order_id, 'pending_review')
        log.exception('Order approval failed')
        await query.message.reply_text(f'ساخت سرویس ناموفق بود؛ سفارش برای بررسی باقی ماند.\n{str(exc)[:1500]}')

# ======================== ROUTER ========================
async def text_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (update.message.text or '').strip()
    if text == BTN_BUY:
        await show_plans(update, context)
    elif text == BTN_ACCOUNT:
        await my_services(update, context)
    elif text == BTN_SUPPORT:
        context.user_data['state'] = 'support'
        await update.message.reply_text('پیام خود را بفرستید؛ برای خروج /cancel را ارسال کنید.')
    elif text == BTN_HELP:
        await update.message.reply_text('برای خرید، پلن را انتخاب کنید و پس از پرداخت رسید را بفرستید. مدیر پرداخت را بررسی می‌کند و سپس سرویس از پنل ساخته می‌شود.\nبرای پشتیبانی دکمه پشتیبانی را بزنید.')
    elif text == BTN_CANCEL or text == '/cancel':
        context.user_data.clear()
        await update.message.reply_text('لغو شد.', reply_markup=KEYBOARD)
    elif context.user_data.get('state') == 'waiting_username':
        await process_username(update, context)
    elif context.user_data.get('state') == 'support':
        await support_message(update, context)
    else:
        await update.message.reply_text('از منوی زیر یک گزینه انتخاب کنید.', reply_markup=KEYBOARD)


async def media_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.user_data.get('state') == 'waiting_receipt':
        await process_receipt(update, context)
    elif context.user_data.get('state') == 'support':
        await support_message(update, context)


async def admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        await update.message.reply_text('دسترسی ندارید.')
        return
    with db_conn() as db:
        rows = db.execute('SELECT status, COUNT(*) n FROM orders GROUP BY status').fetchall()
    stats = '\n'.join(f'{r["status"]}: {r["n"]}' for r in rows) or 'هنوز سفارشی ثبت نشده است.'
    await update.message.reply_text('پنل مدیریت سفارش‌ها\n\n' + stats + '\n\nبرای پاسخ به کاربر: /reply شناسه متن')


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.exception('Unhandled bot error', exc_info=context.error)


def main():
    init_db()
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler(    app.add_handler(CommandHandler('cancel', lambda u, c: text_router(u, c)))
    app.add_handler(CommandHandler('admin', admin))
    app.add_handler(CommandHandler('reply', reply_to_user))
    app.add_handler(CallbackQueryHandler(callbacks))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_router))
    app.add_handler(MessageHandler((filters.PHOTO | filters.Document.IMAGE | filters.Document.ALL) & ~filters.COMMAND, media_router))
    app.add_error_handler(error_handler)
    log.info('Mahi Cloud sales bot is starting')
    app.run_polling(drop_pending_updates=True)


if __name__ == '__main__':
    main()
