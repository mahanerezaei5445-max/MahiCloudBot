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
    link_raw: Any = (
        u_obj.get("subscription_url")
        or u_obj.get("sub_url")
        or u_obj.get("subscription")
        or u_obj.get("link")
        or u_obj.get("vless_link")
        or u_obj.get("config")
        or data.get("subscription_url")
        or data.get("sub_url")
        or data.get("link")
        or ""
    )
    if not link_raw:
        for list_key in ("links", "configs", "subscriptions"):
            arr = u_obj.get(list_key) or data.get(list_key)
            if isinstance(arr, list) and arr:
                first_item = arr[0]
                if isinstance(first_item, str) and first_item.strip():
                    link_raw = first_item.strip()
                    break
                if isinstance(first_item, dict):
                    link_raw = (
                        first_item.get("url")
                        or first_item.get("link")
                        or first_item.get("subscription_url")
                        or ""
                    )
                    if link_raw:
                        break

    clean_uid = str(uid_raw if uid_raw is not None else fallback_uid).strip() or fallback_uid
    clean_link = str(link_raw if link_raw is not None else "").strip()
    return clean_uid, clean_link


async def provision_or_renew_panel_service(order: dict[str, Any]) -> tuple[bool, str, str, str]:
    order_id = _to_pos_int(order.get("id")) or 0
    user_id = _to_pos_int(order.get("user_id")) or 0
    days = _to_non_neg_int(order.get("days"), 0)
    gb = _to_non_neg_int(order.get("gb"), 1)
    mode = str(order.get("mode") or "new")
    target_uid = str(order.get("target_panel_uid") or "").strip()

    username_val = f"u{user_id}_o{order_id}" if mode != "renew" or not target_uid else target_uid
    payload: dict[str, Any] = {
        "username": username_val,
        "data_limit_gb": gb,
        "traffic_limit_gb": gb,
        "expire_days": days,
        "expiry_time": 0 if days <= 0 else days,
        "ip_limit": 0,
        "user_limit": 0,
        "max_devices": 0,
        "note": f"tg_user:{user_id}|order:{order_id}|unlimited_time_user",
    }

    if mode == "renew" and target_uid:
        renew_endpoints = [
            f"/api/users/{target_uid}/renew",
            f"/api/users/{target_uid}",
            f"/api/user/{target_uid}/renew",
            f"/api/user/{target_uid}",
        ]
        ok_put, _, data_put, _ = await _panel_request("PUT", renew_endpoints, payload=payload, timeout=20.0)
        if ok_put:
            uid, link = _extract_service_fields(data_put, target_uid)
            return True, uid or target_uid, link, "تمدید با موفقیت انجام شد"

    create_endpoints = [
        "/api/users",
        "/api/user",
        "/api/create-user",
        "/api/v1/users",
    ]
    ok_post, _, data_post, err_detail = await _panel_request(
        "POST", create_endpoints, payload=payload, timeout=20.0
    )
    if ok_post:
        uid, link = _extract_service_fields(data_post, username_val)
        return True, uid or username_val, link, "سرویس ایجاد شد"

    return False, "", "", err_detail


async def fulfill_order_on_panel(context: ContextTypes.DEFAULT_TYPE, order_id: int) -> tuple[bool, str]:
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
        return False, info

    gb_val = _to_non_neg_int(order.get("gb"), 0)
    days_val = _to_non_neg_int(order.get("days"), 0)
    service_name = f"{order['plan_name']} ({gb_val}GB | {_format_time_limit(days_val)})"
    if not complete_order(order_id, link, panel_uid, service_name, mode=mode):
        return False, "ثبت نهایی سفارش در دیتابیس انجام نشد."

    msg_lines = [
        "✅ سرویس شما با موفقیت فعال شد.",
        f"📦 پلن: {_esc(order['plan_name'])}",
        f"💾 حجم: {gb_val:,} گیگابایت",
        f"🕒 زمان: {_format_time_limit(days_val)}",
        f"👥 محدودیت کاربر: {_format_user_limit()}",
    ]
    if panel_uid:
        msg_lines.append(f"🆔 شناسه سرویس: <code>{_esc(panel_uid)}</code>")
    if link:
        msg_lines.append(f"🔗 لینک اشتراک / کانفیگ:\n<code>{_esc(link)}</code>")
    else:
        msg_lines.append("ℹ️ لینک سرویس در پنل ثبت شد؛ در صورت نیاز با پشتیبانی هماهنگ کنید.")

    target_chat_id = _to_pos_int(order.get("user_id"))
    if target_chat_id:
        try:
            await context.bot.send_message(
                chat_id=target_chat_id,
                text="\n".join(msg_lines),
                parse_mode=ParseMode.HTML,
            )
        except TelegramError as exc:
            log.warning("Failed to DM user %s for order %s: %s", target_chat_id, order_id, exc)

    return True, info
    def main_reply_keyboard() -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton("🛒 خرید سرویس"), KeyboardButton("🔄 تمدید سرویس")],
        [KeyboardButton("💰 کیف پول و شارژ"), KeyboardButton("📱 سرویس‌های من")],
        [KeyboardButton("☎️ پشتیبانی"), KeyboardButton("📖 راهنما")],
    ]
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


def render_custom_gb_invoice(digits: str, mode: str = "new", target_uid: str = "") -> str:
    gb_num = _to_pos_int(digits)
    if gb_num is not None:
        gb_display = f"{gb_num:,} گیگ"
        selected_display = f"{gb_num:,} گیگ"
        amount = gb_num * PRICE_PER_GB
        amount_display = f"{amount:,} تومان"
    else:
        gb_display = "–"
        selected_display = "–"
        amount_display = "0 تومان"

    header_extra = ""
    if mode == "renew" and target_uid:
        header_extra = f"\n🔄 تمدید سرویس: <code>{_esc(target_uid)}</code>"

    return (
        "💼 <b>فاکتور خرید</b>"
        f"{header_extra}\n\n"
        f"• حجم: <b>{gb_display}</b>\n\n"
        "🕒 زمان: <b>زمان نامحدود</b>\n\n"
        "👥 محدودیت کاربر: <b>بدون محدودیت</b>\n\n"
        f"💵 مبلغ: <b>{amount_display}</b>\n\n"
        "↩️ حجم موردنظر خود را با دکمه‌های زیر وارد کنید.\n"
        f"💲 هر گیگ: <b>{PRICE_PER_GB:,} تومان</b>\n"
        f"✔️ حجم انتخاب‌شده: <b>{selected_display}</b>"
    )


def plans_inline_keyboard(
    context: ContextTypes.DEFAULT_TYPE,
    plans: list[dict[str, Any]],
    mode: str = "buy",
    target_uid: str = "",
) -> InlineKeyboardMarkup:
    buttons: list[list[InlineKeyboardButton]] = []
    base_token = _register_uid_ref(context, target_uid) if (mode == "renew" and target_uid) else ""
    for p in plans:
        pid = int(p["id"])
        price_val = _to_non_neg_int(p["price"], 0)
        label = f"{p['name']} — {price_val:,} ت"
        if mode == "renew" and base_token:
            cb_data = f"rnp:{pid}:{base_token}"
            if len(cb_data.encode("utf-8")) > 64:
                cb_data = f"rnp:{pid}:{_register_uid_ref(context, target_uid)}"
        else:
            cb_data = f"buy:{pid}"
        buttons.append([InlineKeyboardButton(label, callback_data=cb_data)])

    custom_cb = "gb_start:new"
    if mode == "renew" and base_token:
        cand = f"gb_start:rn:{base_token}"
        custom_cb = cand if len(cand.encode("utf-8")) <= 64 else f"gb_start:rn:{_register_uid_ref(context, target_uid)}"
    buttons.append([InlineKeyboardButton(f"🔢 حجم دلخواه (هر گیگ {PRICE_PER_GB:,} ت)", callback_data=custom_cb)])
    return InlineKeyboardMarkup(buttons)


def topup_inline_keyboard() -> InlineKeyboardMarkup:
    amounts = [50000, 100000, 200000, 500000]
    row1 = [InlineKeyboardButton(f"{a // 1000}هزار ت", callback_data=f"topup:{a}") for a in amounts[:2]]
    row2 = [InlineKeyboardButton(f"{a // 1000}هزار ت", callback_data=f"topup:{a}") for a in amounts[2:]]
    row3 = [InlineKeyboardButton("✏️ مبلغ دلخواه", callback_data="topup:custom")]
    return InlineKeyboardMarkup([row1, row2, row3])


def order_payment_keyboard(order_id: int, has_wallet_enough: bool) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if has_wallet_enough:
        rows.append([InlineKeyboardButton("💳 پرداخت از موجودی کیف پول", callback_data=f"pay_wallet:{order_id}")])
    rows.append([InlineKeyboardButton("🧾 ارسال عکس رسید کارت‌به‌کارت", callback_data=f"send_rec:{order_id}")])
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


async def open_custom_gb_keypad(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    mode: str = "new",
    target_uid: str = "",
) -> None:
    _reset_user_flow(context)
    context.user_data["state"] = "entering_custom_gb"
    context.user_data["gb_digits"] = ""
    context.user_data["gb_mode"] = mode
    context.user_data["gb_target_uid"] = target_uid

    txt = render_custom_gb_invoice("", mode=mode, target_uid=target_uid)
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
    plans = list_active_plans()
    if mode == "renew" and target_uid:
        title = f"🔄 انتخاب پلن یا حجم دلخواه برای تمدید ({target_name or target_uid}):"
    else:
        title = f"🛒 پلن آماده یا حجم دلخواه (هر گیگ {PRICE_PER_GB:,} ت — نامحدود زمانی/کاربر) را انتخاب کنید:"

    kb = plans_inline_keyboard(context, plans, mode=mode, target_uid=target_uid)
    if update.callback_query and update.callback_query.message:
        await update.callback_query.message.reply_text(title, reply_markup=kb)
    elif update.message:
        await update.message.reply_text(title, reply_markup=kb)


async def show_wallet_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user:
        return
    ensure_user(user.id, user.username or "", _user_display_name(user))
    bal = get_wallet_balance(user.id)
    txt = (
        f"💰 موجودی فعلی کیف پول شما: <b>{bal:,} تومان</b>\n\n"
        "برای افزایش موجودی، یکی از مبالغ زیر را انتخاب کنید یا مبلغ دلخواه بفرستید:"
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
            await update.message.reply_text("📭 شما هنوز سرویس فعالی در ربات ثبت نکرده‌اید.")
        return

    lines = ["📱 <b>سرویس‌های ثبت‌شده شما:</b>\n"]
    for idx, s in enumerate(services[:10], start=1):
        lines.append(f"{idx}. <b>{_esc(s['service_name'])}</b>")
        lines.append(f"   شناسه: <code>{_esc(s['panel_uid'])}</code>")
        if s.get("config_link"):
            lines.append(f"   لینک: <code>{_esc(s['config_link'])}</code>")
    if update.message:
        await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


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
        if len(cb_data.encode("utf-8")) > 64:
            uid_token = _register_uid_ref(context, raw_uid)
            cb_data = f"rns:{uid_token}"
        label = f"🔄 {str(s['service_name'])[:28]}"
        buttons.append([InlineKeyboardButton(label, callback_data=cb_data)])

    await update.message.reply_text(
        "یکی از سرویس‌های زیر را برای تمدید انتخاب کنید:",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def _send_order_summary(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    plan_data: dict[str, Any],
    mode: str = "new",
    target_uid: str = "",
) -> None:
    resolved_uid = resolve_user_service_uid(user_id, target_uid) if mode == "renew" else ""
    if mode == "renew" and not resolved_uid:
        if update.callback_query and update.callback_query.message:
            await update.callback_query.message.reply_text("شناسه سرویس برای تمدید پیدا نشد. لطفاً دوباره تلاش کنید.")
        elif update.message:
            await update.message.reply_text("شناسه سرویس برای تمدید پیدا نشد. لطفاً دوباره تلاش کنید.")
        return

    order_id = create_order(user_id, plan_data, mode=mode, target_panel_uid=resolved_uid)
    wallet_bal = get_wallet_balance(user_id)
    amount = _to_non_neg_int(plan_data["price"], 0)
    gb_val = _to_non_neg_int(plan_data["gb"], 0)
    days_val = _to_non_neg_int(plan_data["days"], 0)
    has_enough = amount > 0 and wallet_bal >= amount

    _reset_user_flow(context)
    context.user_data["state"] = "waiting_order_receipt"
    context.user_data["active_order_id"] = order_id

    txt = (
        f"🧾 سفارش شماره <b>#{order_id}</b> ایجاد شد.\n\n"
        f"📦 سرویس: {_esc(plan_data['name'])}\n"
        f"💾 حجم: <b>{gb_val:,} گیگابایت</b>\n"
        f"🕒 زمان: <b>{_format_time_limit(days_val)}</b>\n"
        f"👥 محدودیت کاربر: <b>{_format_user_limit()}</b>\n"
        f"💵 مبلغ قابل پرداخت: <b>{amount:,} تومان</b>\n"
        f"💰 موجودی کیف پول شما: <b>{wallet_bal:,} تومان</b>\n\n"
        "روش پرداخت را انتخاب کنید یا <b>عکس رسید کارت‌به‌کارت</b> را همین‌جا ارسال نمایید:\n"
        f"💳 شماره کارت: <code>{_esc(CARD_NUMBER)}</code>\n"
        f"👤 به نام: {_esc(CARD_HOLDER)}"
    )
    kb = order_payment_keyboard(order_id, has_enough)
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
            await update.callback_query.message.reply_text("این پلن در دسترس نیست.")
        return
    await _send_order_summary(update, context, user.id, plan, mode=mode, target_uid=target_uid)


async def begin_custom_gb_order(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    gb_amount: int,
    mode: str = "new",
    target_uid: str = "",
) -> None:
    user = update.effective_user
    if not user:
        return
    if gb_amount <= 0:
        if update.callback_query and update.callback_query.message:
            await update.callback_query.message.reply_text("لطفاً ابتدا حجم را با دکمه‌های عددی وارد کنید.")
        return
    custom_plan = {
        "id": 0,
        "name": f"سرویس حجمی {gb_amount:,} گیگ",
        "days": 0,
        "gb": gb_amount,
        "price": gb_amount * PRICE_PER_GB,
    }
    await _send_order_summary(update, context, user.id, custom_plan, mode=mode, target_uid=target_uid)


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
                             async def _notify_admins_photo(
    context: ContextTypes.DEFAULT_TYPE,
    file_id: str,
    caption: str,
    reply_markup: InlineKeyboardMarkup,
) -> None:
    if not ADMIN_IDS:
        log.warning("ADMIN_IDS is empty; receipt notification was not sent to any admin.")
        return
    for adm_id in ADMIN_IDS:
        try:
            await context.bot.send_photo(
                chat_id=adm_id,
                photo=file_id,
                caption=caption[:1024],
                reply_markup=reply_markup,
            )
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
        await _notify_admins_photo(context, file_id, caption, admin_topup_keyboard(topup_id))
        return

    oid = _to_pos_int(context.user_data.get("active_order_id"))
    if oid is not None:
        order = get_order(oid)
        if not order or _to_pos_int(order.get("user_id")) != user.id:
            _reset_user_flow(context)
            await msg.reply_text("سفارش یافت نشد. لطفاً دوباره از منوی خرید اقدام کنید.")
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
            await _notify_admins_photo(context, file_id, caption, admin_order_keyboard(oid))
            return

    if state == "entering_custom_gb":
        await msg.reply_text("ابتدا حجم موردنظر را تایید کنید تا سفارش ایجاد شود و سپس رسید بفرستید.")
        return

    await msg.reply_text(
        "برای ارسال رسید، ابتدا یک پلن یا حجم انتخاب کنید یا از بخش «💰 کیف پول و شارژ» مبلغ شارژ را مشخص کنید."
    )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.message
    if not user or not msg or not msg.text:
        return

    ensure_user(user.id, user.username or "", _user_display_name(user))
    text = msg.text.strip()
    state = context.user_data.get("state", "")

    if state == "waiting_custom_topup":
        digits = text.replace(",", "").replace("٬", "").replace(" ", "")
        amount = _to_pos_int(digits)
        if amount is None:
            await msg.reply_text("لطفاً مبلغ را به صورت عدد مثبت (تومان) وارد کنید یا /cancel بزنید.")
            return
        await start_topup_flow(update, context, amount)
        return

    if text == "🛒 خرید سرویس":
        _reset_user_flow(context)
        await show_plans_menu(update, context, mode="buy")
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
        await msg.reply_text(f"☎️ برای ارتباط با پشتیبانی پیام دهید: {_esc(SUPPORT_USERNAME)}", parse_mode=ParseMode.HTML)
        return

    if text == "📖 راهنما":
        _reset_user_flow(context)
        await help_cmd(update, context)
        return

    _reset_user_flow(context)
    await msg.reply_text("لطفاً یکی از گزینه‌های منو را انتخاب کنید.", reply_markup=main_reply_keyboard())


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not update.message:
        return
    _reset_user_flow(context)
    ensure_user(user.id, user.username or "", _user_display_name(user))
    await update.message.reply_text(
        f"سلام {_esc(_user_display_name(user))} 👋\nبه ربات فروش و مدیریت سرویس خوش آمدید.",
        reply_markup=main_reply_keyboard(),
        parse_mode=ParseMode.HTML,
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    txt = (
        "📖 <b>راهنمای استفاده از ربات:</b>\n"
        f"• از دکمه «🛒 خرید سرویس» می‌توانید حجم دلخواه (هر گیگ {PRICE_PER_GB:,} تومان، زمان نامحدود و بدون محدودیت کاربر) یا پلن آماده انتخاب کنید.\n"
        "• می‌توانید از موجودی کیف پول پرداخت کنید یا عکس رسید کارت‌به‌کارت بفرستید.\n"
        "• برای لغو عملیات جاری دستور /cancel را ارسال کنید.\n"
        "• مدیران می‌توانند اتصال به پنل را با /panel_test بررسی کنند."
    )
    await update.message.reply_text(txt, parse_mode=ParseMode.HTML)


async def support_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text(f"☎️ پشتیبانی: {_esc(SUPPORT_USERNAME)}", parse_mode=ParseMode.HTML)


async def cancel_flow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    _reset_user_flow(context)
    if update.message:
        await update.message.reply_text("عملیات جاری لغو شد.", reply_markup=main_reply_keyboard())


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

    user_id = q.from_user.id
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
        return

    if data.startswith("gb_d:"):
        digit = data.split(":", 1)[1].strip()
        if digit in "0123456789":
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
                render_custom_gb_invoice(cur_digits, mode=mode, target_uid=target_uid),
            )
        return

    if data == "gb_clr":
        context.user_data["state"] = "entering_custom_gb"
        context.user_data["gb_digits"] = ""
        mode = str(context.user_data.get("gb_mode") or "new")
        target_uid = str(context.user_data.get("gb_target_uid") or "")
        await _safe_edit_gb_message(
            q,
            render_custom_gb_invoice("", mode=mode, target_uid=target_uid),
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
        await begin_custom_gb_order(update, context, gb_val, mode=mode, target_uid=target_uid)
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

    if data.startswith("rns:"):
        raw_token = data.split(":", 1)[1].strip()
        if raw_token:
            full_uid = _lookup_uid_ref(context, user_id, raw_token)
            if full_uid:
                await show_plans_menu(update, context, mode="renew", target_uid=full_uid, target_name=full_uid)
        return

    if data.startswith("rnp:"):
        parts = data.split(":", 2)
        if len(parts) == 3:
            pid = _to_pos_int(parts[1])
            puid = _lookup_uid_ref(context, user_id, parts[2].strip())
            if pid is not None and puid:
                await begin_buy(update, context, pid, mode="renew", target_uid=puid)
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
        if order_id is not None:
            order = get_order(order_id)
            if order and _to_pos_int(order.get("user_id")) == user_id:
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
        order = get_order(order_id)
        if not order or _to_pos_int(order.get("user_id")) != user_id:
            await q.message.reply_text("سفارش یافت نشد.")
            return
        if order["status"] not in ("awaiting_receipt", "pending_review"):
            await q.message.reply_text("این سفارش قابل پرداخت از کیف پول نیست.")
            return

        amt = _to_non_neg_int(order["amount"], 0)
        if amt <= 0 or not adjust_wallet_balance(user_id, -amt):
            await q.message.reply_text("موجودی کیف پول شما کافی نیست.")
            return

        ok, msg_txt = await fulfill_order_on_panel(context, order_id)
        if ok:
            _reset_user_flow(context)
            await q.message.reply_text("✅ پرداخت از کیف پول انجام شد و سرویس شما فعال گردید.")
        else:
            if not adjust_wallet_balance(user_id, amt):
                log.error("CRITICAL: Failed to refund %s to user %s after panel error", amt, user_id)
            await q.message.reply_text(
                f"⚠️ پرداخت انجام شد اما فعال‌سازی در پنل ناموفق بود؛ مبلغ به کیف پول برگشت داده شد.\nعلت: {msg_txt}"
            )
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
            ok, msg_txt = await fulfill_order_on_panel(context, item_id)
            if ok:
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
            await _safe_edit_caption(q, (q.message.caption or "") + "\n\n❌ رد شد.")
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
            await _safe_edit_caption(q, (q.message.caption or "") + "\n\n✅ شارژ تایید شد.")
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
            await _safe_edit_caption(q, (q.message.caption or "") + "\n\n❌ رد شد.")
            return


def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN تنظیم نشده است.")

    init_db()
    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("support", support_cmd))
    app.add_handler(CommandHandler("cancel", cancel_flow))
    app.add_handler(CommandHandler("panel_test", panel_test_cmd))

    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_error_handler(_error_handler)

    log.info("Bot started.")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
    
