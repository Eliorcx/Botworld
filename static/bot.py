import os
import logging
import requests
from datetime import datetime, timezone, timedelta

from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
)
from telegram.error import TelegramError
from telegram.ext import (
    ApplicationBuilder, CommandHandler, CallbackQueryHandler,
    ContextTypes, MessageHandler, filters
)

from app import (
    app, db, User, CreatedBot, BotMember, AppSetting, SupportMessage, PublishedApp, OWNER_ID,
    MINI_APP_URL, SUPPORT_USERNAME, generate_special_id,
    encrypt_token, decrypt_token, telegram_request, BotConfiguration, configure_created_bot_webhook, enforce_user_plan,
    ai_request_is_restricted
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
TOKEN = os.getenv("BOT_TOKEN", "").strip()
CHANNELS = [
    ("Developer Updates", "@Elior_updates", "https://t.me/Elior_updates"),
    ("Official Channel", "@Bot_world_officials", "https://t.me/Bot_world_officials"),
]


def main_menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("👤 My Account", callback_data="account")],
        [InlineKeyboardButton("🤖 Create Bot", callback_data="create")],
        [InlineKeyboardButton("📂 My Bots", callback_data="mybots")],
        [InlineKeyboardButton("⭐ Premium", callback_data="premium")],
        [InlineKeyboardButton("📊 Statistics", callback_data="stats")],
        [InlineKeyboardButton("💬 Support", callback_data="support")],
        [InlineKeyboardButton("📢 Promotion", callback_data="promotion")],
    ])


def mini_app_button():
    if not MINI_APP_URL:
        return None
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(
            "🛠 Open Mini App (Owner Testing)",
            web_app=WebAppInfo(url=MINI_APP_URL)
        )
    ]])


def get_or_create_user(telegram_user):
    user = User.query.filter_by(telegram_id=telegram_user.id).first()
    if not user:
        user = User(
            telegram_id=telegram_user.id,
            special_id=generate_special_id(),
            username=telegram_user.username,
            first_name=telegram_user.first_name or "User",
        )
        db.session.add(user)
    else:
        user.username = telegram_user.username
        user.first_name = telegram_user.first_name or "User"
    db.session.commit()
    enforce_user_plan(user)
    return user


def is_premium(user):
    expiry = user.premium_until
    if not expiry:
        return False
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    return expiry > datetime.now(timezone.utc)


def start_count(telegram_id):
    key = f"creator_start_count:{telegram_id}"
    row = AppSetting.query.filter_by(key=key).first()
    count = int(row.value or 0) if row else 0
    if row:
        row.value = count + 1
    else:
        db.session.add(AppSetting(key=key, value=1))
    db.session.commit()
    return count + 1


def channel_keyboard():
    rows = [
        [InlineKeyboardButton(f"Join {name}", url=url)]
        for name, _chat, url in CHANNELS
    ]
    rows.append([InlineKeyboardButton("✅ I've Joined", callback_data="verify_channels")])
    return InlineKeyboardMarkup(rows)


async def membership_ok(context, telegram_id):
    for _name, chat, _url in CHANNELS:
        try:
            member = await context.bot.get_chat_member(chat_id=chat, user_id=telegram_id)
            if member.status in ("left", "kicked"):
                return False
            if member.status == "restricted" and not getattr(member, "is_member", False):
                return False
        except TelegramError:
            logging.exception("Could not verify channel membership for %s", chat)
            return False
    return True


async def show_channel_gate(message):
    await message.reply_text(
        "📢 BOT WORLD CHANNELS\n\n"
        "Kindly join both compulsory channels, then tap I've Joined.",
        reply_markup=channel_keyboard(),
    )


async def deliver_pending_premium_notification(context, user):
    pending = setting_value("pending_premium_notifications", {})
    item = pending.get(str(user.telegram_id))
    if not item:
        return
    expiry = datetime.fromisoformat(item["expires_at"])
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    if expiry <= datetime.now(timezone.utc):
        pending.pop(str(user.telegram_id), None)
        save_setting("pending_premium_notifications", pending)
        return
    activated = datetime.fromisoformat(item["activated_at"])
    if activated.tzinfo is None:
        activated = activated.replace(tzinfo=timezone.utc)
    await context.bot.send_message(
        user.telegram_id,
        "⭐ BOT WORLD Premium is now active.\n"
        f"Activated: {activated.astimezone(timezone.utc):%Y-%m-%d %H:%M UTC}\n"
        f"Expires: {expiry.astimezone(timezone.utc):%Y-%m-%d %H:%M UTC}"
    )
    pending.pop(str(user.telegram_id), None)
    save_setting("pending_premium_notifications", pending)


async def show_main_menu(message, user):
    await message.reply_text(
        f"👋 Welcome to BOT WORLD, {user.first_name}!\n\n"
        "Create and manage your own Telegram bots. Choose an option:",
        reply_markup=main_menu(),
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    with app.app_context():
        user = get_or_create_user(update.effective_user)
        banned = [int(item) for item in setting_value("botworld_banned_users", [])]
        if user.telegram_id in banned:
            await update.message.reply_text(
                "Your account has been banned. All features have been stopped.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Request an Appeal", callback_data="appeal")]]),
            )
            return
        count = start_count(update.effective_user.id)
        if count == 1:
            await update.message.reply_text(
                "Welcome to BOT WORLD! Your creator account has been registered.\n\n"
                "Send /start again to continue."
            )
            return
        if not await membership_ok(context, update.effective_user.id):
            await show_channel_gate(update.message)
            return
        await deliver_pending_premium_notification(context, user)
        await show_main_menu(update.message, user)


def owner_back_keyboard():
    return InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back to Owner Panel", callback_data="owner_home")]])


def owner_menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("⭐ Activate Premium", callback_data="owner_premium_on")],
        [InlineKeyboardButton("⛔ Disable Premium", callback_data="owner_premium_off")],
        [InlineKeyboardButton("🚫 Ban User", callback_data="owner_ban")],
        [InlineKeyboardButton("✅ Unban User", callback_data="owner_unban")],
        [InlineKeyboardButton("🔎 Search User", callback_data="owner_search")],
        [InlineKeyboardButton("▶️ Start Bot", callback_data="owner_start_bot")],
        [InlineKeyboardButton("⏹ Stop Bot", callback_data="owner_stop_bot")],
        [InlineKeyboardButton("📩 Appeals", callback_data="owner_appeals")],
        [InlineKeyboardButton("📢 Broadcast", callback_data="owner_broadcast")],
        [InlineKeyboardButton("🛠 Mini App Testing", callback_data="owner_miniapp")],
    ])


def platform_owner(user_id):
    return bool(OWNER_ID) and str(user_id) == str(OWNER_ID)


def setting_value(key, default=None):
    row = AppSetting.query.filter_by(key=key).first()
    return row.value if row else default


def save_setting(key, value):
    row = AppSetting.query.filter_by(key=key).first()
    if row:
        row.value = value
    else:
        db.session.add(AppSetting(key=key, value=value))
    db.session.commit()


async def admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if platform_owner(update.effective_user.id):
        await update.message.reply_text(
            "👑 BOT WORLD PLATFORM OWNER PANEL\n\n"
            "Manage creator accounts, Premium access and connected bots.",
            reply_markup=owner_menu(),
        )
        return
    await update.message.reply_text(
        "The admin panel for your created bot is opened inside that bot.\n\n"
        "Open your own created bot and send /admin."
    )


async def menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query.data == "owner_home":
        if not platform_owner(query.from_user.id):
            await query.answer("Access denied.", show_alert=True)
            return
        context.user_data.pop("owner_action", None)
        context.user_data.pop("broadcast_audience", None)
        context.user_data.pop("appeal_index", None)
        context.user_data.pop("support_message_id", None)
        await query.answer()
        await query.edit_message_text("👑 BOT WORLD OWNER PANEL", reply_markup=owner_menu())
        return
    if query.data.startswith("owner_broadcast_"):
        if not platform_owner(query.from_user.id):
            await query.answer("Access denied.", show_alert=True)
            return
        audience = query.data.rsplit("_", 1)[1]
        if audience not in ("users", "bots", "both"):
            await query.answer("Invalid audience.", show_alert=True)
            return
        context.user_data["broadcast_audience"] = audience
        context.user_data["owner_action"] = "broadcast_text"
        await query.answer()
        await query.message.reply_text("Send the broadcast text, photo, video, document, audio or voice note.")
        return
    if query.data.startswith("owner_appeal_reply_"):
        if not platform_owner(query.from_user.id):
            await query.answer("Access denied.", show_alert=True)
            return
        await query.answer()
        appeal_index = int(query.data.rsplit("_", 1)[1])
        context.user_data["owner_action"] = "appeal_reply"
        context.user_data["appeal_index"] = appeal_index
        await query.message.reply_text("Send your reply to this appeal.", reply_markup=owner_back_keyboard())
        return
    if query.data.startswith("owner_support_reply_"):
        if not platform_owner(query.from_user.id):
            await query.answer("Access denied.", show_alert=True)
            return
        await query.answer()
        message_id = int(query.data.rsplit("_", 1)[1])
        context.user_data["owner_action"] = "support_reply"
        context.user_data["support_message_id"] = message_id
        await query.message.reply_text(f"Send the reply for support message #{message_id}.")
        return
    if query.data.startswith("owner_"):
        if not platform_owner(query.from_user.id):
            await query.answer("Access denied.", show_alert=True)
            return
        await query.answer()
        action = query.data[len("owner_"):]
        if action == "miniapp":
            await query.message.reply_text("Owner-only Mini App testing:", reply_markup=mini_app_button())
            return
        if action == "appeals":
            appeals = setting_value("botworld_appeals", [])
            if not appeals:
                await query.message.reply_text("There are no appeals.")
            else:
                start_index = max(0, len(appeals) - 20)
                for index in range(start_index, len(appeals)):
                    item = appeals[index]
                    await query.message.reply_text(
                        f"Appeal from {item.get('special_id')}\nTelegram ID: {item.get('telegram_id')}\n\n{item.get('message')}",
                        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Reply", callback_data=f"owner_appeal_reply_{index}")]]),
                    )
                await query.message.reply_text("Owner Panel", reply_markup=owner_back_keyboard())
            return
        if action == "broadcast":
            await query.message.reply_text(
                "Choose the broadcast audience:",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("BOT WORLD Users", callback_data="owner_broadcast_users")],
                    [InlineKeyboardButton("Created Bot Users", callback_data="owner_broadcast_bots")],
                    [InlineKeyboardButton("Both", callback_data="owner_broadcast_both")],
                    [InlineKeyboardButton("⬅️ Back", callback_data="owner_home")],
                ]),
            )
            return
        prompts = {
            "premium_on": "Send Special User ID and duration, e.g. BW123456 7d. Units: m, h, d, w, mo.",
            "premium_off": "Send the user's Special User ID.",
            "ban": "Send the user's Special User ID to ban.",
            "unban": "Send the user's Special User ID to unban.",
            "search": "Send username, Telegram ID or Special User ID.",
            "start_bot": "Send bot username or numeric bot ID.",
            "stop_bot": "Send bot username or numeric bot ID.",
        }
        context.user_data["owner_action"] = action
        await query.message.reply_text(prompts.get(action, "Unknown action."))
        return
    if query.data == "appeal":
        await query.answer()
        context.user_data["awaiting_appeal"] = True
        await query.message.reply_text("Please describe your appeal in one message.")
        return
    await query.answer()
    with app.app_context():
        user = get_or_create_user(query.from_user)
        banned = [int(item) for item in setting_value("botworld_banned_users", [])]
        if user.telegram_id in banned:
            await query.message.reply_text(
                "Your account has been banned. All features have been stopped.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Request an Appeal", callback_data="appeal")]]),
            )
            return
        if query.data == "verify_channels":
            if not await membership_ok(context, query.from_user.id):
                await query.edit_message_text(
                    "Kindly join all channels first, then tap I've Joined.",
                    reply_markup=channel_keyboard(),
                )
                return
            await deliver_pending_premium_notification(context, user)
            await query.edit_message_text(
                f"👋 Welcome to BOT WORLD, {user.first_name}!\n\nChoose an option below:",
                reply_markup=main_menu(),
            )
        elif query.data == "account":
            active = CreatedBot.query.filter_by(owner_id=user.id, deleted=False, active=True).count()
            deleted = CreatedBot.query.filter_by(owner_id=user.id, deleted=True).count()
            plan = "Premium" if is_premium(user) else "Free"
            expiry = user.premium_until
            if expiry and expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
            expiry_text = expiry.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if expiry else "Not active"
            await query.edit_message_text(
                "👤 MY ACCOUNT\n\n"
                f"Special User ID: {user.special_id}\nTelegram ID: {user.telegram_id}\n"
                f"Active Bots: {active}\nDeleted Bots: {deleted}\nAccount Plan: {plan}\nPremium Expiry: {expiry_text}",
            )
        elif query.data == "create":
            await query.edit_message_text(
                "🤖 CREATE BOT\n\n1. Open @BotFather and create your Telegram bot.\n"
                "2. Copy the API token BotFather gives you.\n3. Tap Connect Your Bot Token and send the token here.\n\n"
                "Free accounts can have up to 6 active bots. Premium accounts have no platform limit.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🤖 Open @BotFather", url="https://t.me/BotFather")],
                    [InlineKeyboardButton("🔐 Connect Your Bot Token", callback_data="connect_token")],
                    [InlineKeyboardButton("⬅️ Main Menu", callback_data="home")],
                ]),
            )
        elif query.data == "connect_token":
            context.user_data["awaiting_bot_token"] = True
            await query.message.reply_text("🔐 Send your BotFather API token in this private chat. It will be validated and stored encrypted. Never send it in a group.")
        elif query.data == "mybots":
            bots = CreatedBot.query.filter_by(owner_id=user.id, deleted=False).order_by(CreatedBot.created_at.desc()).all()
            if not bots:
                await query.edit_message_text("📂 You have not connected any bots yet.", reply_markup=main_menu())
            else:
                rows = []
                for item in bots:
                    rows.append([
                        InlineKeyboardButton(f"{item.name} (@{item.username})", callback_data=f"createdbot_detail_{item.id}"),
                        InlineKeyboardButton("🗑 Delete", callback_data=f"createdbot_delete_{item.id}"),
                    ])
                rows.append([InlineKeyboardButton("⬅️ Main Menu", callback_data="home")])
                await query.edit_message_text("📂 YOUR BOTS\nSelect a bot to view its details. Each bot also has a Delete action.", reply_markup=InlineKeyboardMarkup(rows))
        elif query.data.startswith("createdbot_detail_"):
            bot_id = int(query.data.rsplit("_", 1)[1])
            created = CreatedBot.query.filter_by(id=bot_id, owner_id=user.id, deleted=False).first()
            if not created:
                await query.answer("Bot not found.", show_alert=True)
                return
            connected = created.created_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if created.created_at else "Unknown"
            await query.edit_message_text(
                f"🤖 {created.name} (@{created.username})\n\nAPI Token: ••••••••••••••••\nConnected: {connected}\nStatus: {'Active' if created.active else 'Stopped'}",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("👁 Reveal Token", callback_data=f"createdbot_reveal_{created.id}")],
                    [InlineKeyboardButton("⏹ Stop Bot" if created.active else "▶️ Start Bot", callback_data=f"createdbot_stop_{created.id}" if created.active else f"createdbot_start_{created.id}")],
                    [InlineKeyboardButton("🗑 Delete Bot", callback_data=f"createdbot_delete_{created.id}")],
                    [InlineKeyboardButton("⬅️ My Bots", callback_data="mybots")],
                ]),
            )
        elif query.data.startswith("createdbot_start_"):
            bot_id = int(query.data.rsplit("_", 1)[1])
            created = CreatedBot.query.filter_by(id=bot_id, owner_id=user.id, deleted=False).first()
            if not created:
                await query.answer("Bot not found.", show_alert=True)
                return
            if not user.is_premium and not created.active:
                active_count = CreatedBot.query.filter_by(owner_id=user.id, active=True, deleted=False).count()
                if active_count >= 6:
                    await query.answer("Your Free plan allows six active bots. Upgrade to Premium to start more.", show_alert=True)
                    return
            try:
                started = configure_created_bot_webhook(created, decrypt_token(created.encrypted_token))
            except Exception:
                started = False
            if started:
                await query.answer("Bot started.")
                await query.edit_message_text(f"@{created.username} is active.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ My Bots", callback_data="mybots")]]))
            else:
                await query.answer("Webhook setup is not ready.", show_alert=True)
        elif query.data.startswith("createdbot_stop_"):
            bot_id = int(query.data.rsplit("_", 1)[1])
            created = CreatedBot.query.filter_by(id=bot_id, owner_id=user.id, deleted=False).first()
            if not created:
                await query.answer("Bot not found.", show_alert=True)
                return
            try:
                telegram_request("deleteWebhook", token=decrypt_token(created.encrypted_token), payload={"drop_pending_updates": False})
            except Exception:
                pass
            created.active = False
            db.session.commit()
            await query.answer("Bot stopped.")
            await query.edit_message_text(f"@{created.username} is stopped.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("▶️ Start Bot", callback_data=f"createdbot_start_{created.id}")], [InlineKeyboardButton("⬅️ My Bots", callback_data="mybots")]]))
        elif query.data.startswith("createdbot_reveal_"):
            bot_id = int(query.data.rsplit("_", 1)[1])
            created = CreatedBot.query.filter_by(id=bot_id, owner_id=user.id, deleted=False).first()
            if not created:
                await query.answer("Bot not found.", show_alert=True)
                return
            token_value = decrypt_token(created.encrypted_token)
            await context.bot.send_message(
                chat_id=query.from_user.id,
                text=f"🔐 API token for @{created.username}\n\n{token_value}\n\nKeep this token private.",
            )
            await query.answer("Token sent in this private chat.")
        elif query.data.startswith("createdbot_delete_"):
            bot_id = int(query.data.rsplit("_", 1)[1])
            created = CreatedBot.query.filter_by(id=bot_id, owner_id=user.id, deleted=False).first()
            if not created:
                await query.answer("Bot not found.", show_alert=True)
                return
            try:
                telegram_request("deleteWebhook", token=decrypt_token(created.encrypted_token), payload={"drop_pending_updates": False})
            except Exception:
                pass
            created.active = False
            created.deleted = True
            db.session.commit()
            await query.edit_message_text("Bot deleted from your BOT WORLD account.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ My Bots", callback_data="mybots")]]))
        elif query.data == "premium":
            await query.edit_message_text(
                "⭐ BOT WORLD PREMIUM\n\n• Unlimited bot creation\n• No watermark\n"
                "• Customizable statistics\n• No channel restrictions\n• More premium features\n\n"
                "Contact the platform owner for activation.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("💎 Get Premium Now", url="https://t.me/Elior_plus")],
                    [InlineKeyboardButton("⬅️ Main Menu", callback_data="home")],
                ]),
            )
        elif query.data == "stats":
            total = CreatedBot.query.filter_by(owner_id=user.id, deleted=False).count()
            active = CreatedBot.query.filter_by(owner_id=user.id, deleted=False, active=True).count()
            await query.edit_message_text(
                f"📊 YOUR STATISTICS\n\nTotal Bots: {total}\nActive Bots: {active}\n"
                f"Account Plan: {'Premium' if is_premium(user) else 'Free'}",
                reply_markup=main_menu(),
            )
        elif query.data == "support":
            await query.edit_message_text(
                "💬 SUPPORT\n\nSend your support message through the BOT WORLD Mini App, or contact the support owner.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("Contact Support", url="https://t.me/Elior_plus")],
                    [InlineKeyboardButton("⬅️ Main Menu", callback_data="home")],
                ]),
            )
        elif query.data == "promotion":
            await query.edit_message_text("📢 PROMOTION\n\nComing Soon!", reply_markup=main_menu())
        elif query.data == "home":
            await query.edit_message_text("BOT WORLD MAIN MENU", reply_markup=main_menu())


async def receive_broadcast_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not platform_owner(update.effective_user.id):
        return
    if context.user_data.get("owner_action") != "broadcast_text":
        await update.message.reply_text("Open the owner Broadcast option first, then choose an audience.")
        return

    audience = context.user_data.pop("broadcast_audience", "users")
    context.user_data.pop("owner_action", None)
    message = update.message
    caption = (message.caption or "")[:1000]
    if ai_request_is_restricted(caption):
        await update.message.reply_text("That media broadcast cannot be sent.")
        return
    media_method = None
    media_field = None
    file_id = None
    if message.photo:
        media_method, media_field, file_id = "sendPhoto", "photo", message.photo[-1].file_id
    elif message.video:
        media_method, media_field, file_id = "sendVideo", "video", message.video.file_id
    elif message.document:
        media_method, media_field, file_id = "sendDocument", "document", message.document.file_id
    elif message.audio:
        media_method, media_field, file_id = "sendAudio", "audio", message.audio.file_id
    elif message.voice:
        media_method, media_field, file_id = "sendVoice", "voice", message.voice.file_id
    if not file_id:
        await update.message.reply_text("That media type is not supported for broadcast.")
        return

    sent = 0
    failed = 0
    with app.app_context():
        user_ids = [recipient.telegram_id for recipient in User.query.all()] if audience in ("users", "both") else []
        bot_targets = []
        if audience in ("bots", "both"):
            for created in CreatedBot.query.filter_by(active=True, deleted=False).all():
                token_value = decrypt_token(created.encrypted_token)
                member_ids = [
                    recipient.telegram_id
                    for recipient in BotMember.query.filter_by(bot_id=created.id, verified=True).all()
                ]
                bot_targets.append((token_value, member_ids))

    for recipient_id in user_ids:
        try:
            await context.bot.copy_message(
                chat_id=recipient_id,
                from_chat_id=update.effective_chat.id,
                message_id=message.message_id,
            )
            sent += 1
        except TelegramError:
            failed += 1

    if bot_targets:
        telegram_file = await context.bot.get_file(file_id)
        file_bytes = bytes(await telegram_file.download_as_bytearray())
        filename = "broadcast-media"
        mime_type = "application/octet-stream"
        for token_value, member_ids in bot_targets:
            for recipient_id in member_ids:
                try:
                    response = requests.post(
                        f"https://api.telegram.org/bot{token_value}/{media_method}",
                        data={"chat_id": recipient_id, "caption": caption},
                        files={media_field: (filename, file_bytes, mime_type)},
                        timeout=30,
                    )
                    if response.ok and response.json().get("ok"):
                        sent += 1
                    else:
                        failed += 1
                except (requests.RequestException, ValueError):
                    failed += 1

    await update.message.reply_text(f"Media broadcast finished. Sent: {sent}. Failed: {failed}.")


async def receive_bot_token(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.user_data.get("awaiting_support_message"):
        context.user_data.pop("awaiting_support_message", None)
        message_text = (update.message.text or "").strip()
        if not message_text or len(message_text) > 4000:
            await update.message.reply_text("Please send a support message of up to 4000 characters.")
            return
        with app.app_context():
            user = get_or_create_user(update.effective_user)
            support_message = SupportMessage(user_id=user.id, message=message_text)
            db.session.add(support_message)
            db.session.commit()
            message_id = support_message.id
        await update.message.reply_text("Your support message has been sent to BOT WORLD Support.")
        if OWNER_ID:
            try:
                await context.bot.send_message(
                    chat_id=int(OWNER_ID),
                    text=f"💬 New support message #{message_id}\\nFrom: {user.special_id}\\nTelegram ID: {user.telegram_id}\\n\\n{message_text[:3500]}",
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Reply", callback_data=f"owner_support_reply_{message_id}")]]),
                )
            except TelegramError:
                pass
        return

    if context.user_data.get("awaiting_appeal"):
        context.user_data.pop("awaiting_appeal", None)
        with app.app_context():
            user = get_or_create_user(update.effective_user)
            appeals = setting_value("botworld_appeals", [])
            appeals.append({
                "special_id": user.special_id,
                "telegram_id": user.telegram_id,
                "message": (update.message.text or "")[:4000],
                "created_at": datetime.now(timezone.utc).isoformat(),
                "reply": None,
            })
            appeals = appeals[-500:]
            save_setting("botworld_appeals", appeals)
            appeal_index = len(appeals) - 1
        await update.message.reply_text("Appeal submitted successfully.")
        if OWNER_ID:
            try:
                await context.bot.send_message(
                    chat_id=int(OWNER_ID),
                    text=f"📩 New BOT WORLD appeal\nSpecial ID: {user.special_id}\nTelegram ID: {user.telegram_id}\n\n{(update.message.text or '')[:3500]}",
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Reply", callback_data=f"owner_appeal_reply_{appeal_index}")]]),
                )
            except TelegramError:
                pass
        return

    with app.app_context():
        current_user = get_or_create_user(update.effective_user)
        banned_ids = {str(value) for value in setting_value("botworld_banned_users", [])}
        if str(current_user.telegram_id) in banned_ids and not platform_owner(update.effective_user.id):
            await update.message.reply_text(
                "Your account has been banned. All features have been stopped.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Request an Appeal", callback_data="appeal")]]),
            )
            return

    action = context.user_data.get("owner_action")
    if action:
        if not platform_owner(update.effective_user.id):
            context.user_data.pop("owner_action", None)
            return
        value = (update.message.text or "").strip()
        context.user_data.pop("owner_action", None)
        with app.app_context():
            if action == "appeal_reply":
                appeal_index = context.user_data.pop("appeal_index", None)
                appeals = setting_value("botworld_appeals", [])
                if appeal_index is None or appeal_index < 0 or appeal_index >= len(appeals):
                    await update.message.reply_text("Appeal not found.")
                    return
                appeal = appeals[appeal_index]
                try:
                    await context.bot.send_message(
                        chat_id=int(appeal["telegram_id"]),
                        text="💬 BOT WORLD APPEAL RESPONSE\n\n" + value[:3500],
                    )
                    appeal["reply"] = value[:3500]
                    appeal["replied_at"] = datetime.now(timezone.utc).isoformat()
                    save_setting("botworld_appeals", appeals)
                    await update.message.reply_text("Appeal reply sent.")
                except TelegramError:
                    await update.message.reply_text("The reply could not be delivered.")
                return
            if action == "broadcast_audience":
                audience = value.lower()
                if audience not in ("users", "bots", "both"):
                    context.user_data["owner_action"] = "broadcast_audience"
                    await update.message.reply_text("Choose users, bots, or both.")
                    return
                context.user_data["broadcast_audience"] = audience
                context.user_data["owner_action"] = "broadcast_text"
                await update.message.reply_text("Now send the broadcast text.")
                return
            if action == "broadcast_text":
                if ai_request_is_restricted(value):
                    await update.message.reply_text("That broadcast cannot be sent.")
                    return
                audience = context.user_data.pop("broadcast_audience", "users")
                sent = 0
                failed = 0
                if audience in ("users", "both"):
                    for recipient in User.query.all():
                        try:
                            await context.bot.send_message(recipient.telegram_id, value[:3500])
                            sent += 1
                        except TelegramError:
                            failed += 1
                if audience in ("bots", "both"):
                    for created in CreatedBot.query.filter_by(active=True, deleted=False).all():
                        members = BotMember.query.filter_by(bot_id=created.id, verified=True).all()
                        token_value = decrypt_token(created.encrypted_token)
                        for recipient in members:
                            try:
                                telegram_request("sendMessage", token=token_value, payload={"chat_id": recipient.telegram_id, "text": value[:3500]})
                                sent += 1
                            except Exception:
                                failed += 1
                await update.message.reply_text(f"Broadcast finished. Sent: {sent}. Failed: {failed}.")
                return
            if action == "support_reply":
                message_id = context.user_data.pop("support_message_id", None)
                support_message = db.session.get(SupportMessage, message_id) if message_id else None
                if not support_message:
                    await update.message.reply_text("Support message not found.")
                    return
                reply_text = value[:4000]
                support_message.reply = reply_text
                support_message.is_read = True
                db.session.commit()
                recipient = db.session.get(User, support_message.user_id)
                if recipient:
                    try:
                        await context.bot.send_message(recipient.telegram_id, "💬 BOT WORLD SUPPORT REPLY\\n\\n" + reply_text)
                    except TelegramError:
                        pass
                await update.message.reply_text("Reply saved and sent to the user.")
                return
            if action == "search":
                user = User.query.filter(
                    db.or_(
                        User.special_id.ilike(value),
                        User.username.ilike(value.lstrip("@")),
                        User.telegram_id.cast(db.String) == value,
                    )
                ).first()
                if not user:
                    await update.message.reply_text("User Not Found.")
                    return
                total = CreatedBot.query.filter_by(owner_id=user.id).count()
                active = CreatedBot.query.filter_by(owner_id=user.id, deleted=False, active=True).count()
                await update.message.reply_text(
                    f"🔎 USER FOUND\n\nSpecial User ID: {user.special_id}\n"
                    f"Telegram ID: {user.telegram_id}\nUsername: @{user.username or 'Not set'}\n"
                    f"Total Bots Created: {total}\nActive Bots: {active}\n"
                    f"Plan: {'Premium' if is_premium(user) else 'Free'}"
                )
                return
            if action in ("premium_on", "premium_off", "ban", "unban"):
                parts = value.split()
                user = User.query.filter_by(special_id=parts[0].upper()).first() if parts else None
                if not user:
                    await update.message.reply_text("User Not Found.")
                    return
                if action == "premium_on":
                    import re
                    if len(parts) != 2:
                        await update.message.reply_text("Use: BW123456 7d.")
                        return
                    match = re.fullmatch(r"([1-9][0-9]*)(m|h|d|w|mo)", parts[1].lower())
                    if not match:
                        await update.message.reply_text("Invalid duration. Use 1m, 2m, 1h, 1d, 1w, 7d or 1mo.")
                        return
                    amount, unit = int(match.group(1)), match.group(2)
                    delta = {
                        "m": timedelta(minutes=amount),
                        "h": timedelta(hours=amount),
                        "d": timedelta(days=amount),
                        "w": timedelta(weeks=amount),
                        "mo": timedelta(days=30 * amount),
                    }[unit]
                    now = datetime.now(timezone.utc)
                    user.premium_activated_at = now
                    user.premium_until = now + delta
                    db.session.commit()
                    await update.message.reply_text(
                        f"Premium activated for {user.special_id}.\nActivated: {now:%Y-%m-%d %H:%M UTC}\nExpires: {user.premium_until:%Y-%m-%d %H:%M UTC}"
                    )
                    if await membership_ok(context, user.telegram_id):
                        try:
                            await context.bot.send_message(user.telegram_id, f"⭐ BOT WORLD Premium activated.\nActivated: {now:%Y-%m-%d %H:%M UTC}\nExpires: {user.premium_until:%Y-%m-%d %H:%M UTC}")
                        except TelegramError:
                            pass
                    else:
                        pending = setting_value("pending_premium_notifications", {})
                        pending[str(user.telegram_id)] = {
                            "activated_at": now.isoformat(),
                            "expires_at": user.premium_until.isoformat(),
                        }
                        save_setting("pending_premium_notifications", pending)
                    return
                if action == "premium_off":
                    user.premium_until = None
                    db.session.commit()
                    await update.message.reply_text("Premium disabled.")
                    try:
                        await context.bot.send_message(user.telegram_id, "Your BOT WORLD Premium membership has been disabled. Your account is now on the Free plan.")
                    except TelegramError:
                        pass
                    return
                banned = [int(item) for item in setting_value("botworld_banned_users", [])]
                if action == "ban":
                    already_banned = user.telegram_id in banned
                    if not already_banned:
                        banned.append(user.telegram_id)
                        previous_states = setting_value("botworld_ban_bot_states", {})
                        previous_states[str(user.telegram_id)] = {
                            "bots": {
                                str(item.id): bool(item.active)
                                for item in CreatedBot.query.filter_by(owner_id=user.id, deleted=False).all()
                            },
                            "published_apps": {
                                str(item.id): bool(item.published)
                                for item in PublishedApp.query.filter_by(owner_id=user.id).all()
                            },
                        }
                        save_setting("botworld_ban_bot_states", previous_states)
                    for bot in CreatedBot.query.filter_by(owner_id=user.id, deleted=False).all():
                        try:
                            telegram_request("deleteWebhook", token=decrypt_token(bot.encrypted_token), payload={"drop_pending_updates": False})
                        except Exception:
                            pass
                        bot.active = False
                    for site in PublishedApp.query.filter_by(owner_id=user.id).all():
                        site.published = False
                    save_setting("botworld_banned_users", banned)
                    db.session.commit()
                    await update.message.reply_text("User banned. All their connected bots have been stopped.")
                    try:
                        await context.bot.send_message(
                            user.telegram_id,
                            "Your account has been banned. All features have been stopped.",
                            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Request an Appeal", callback_data="appeal")]]),
                        )
                    except TelegramError:
                        pass
                    return
                banned = [item for item in banned if item != user.telegram_id]
                save_setting("botworld_banned_users", banned)
                previous_states = setting_value("botworld_ban_bot_states", {})
                restore = previous_states.pop(str(user.telegram_id), {})
                save_setting("botworld_ban_bot_states", previous_states)
                bot_restore = restore.get("bots", restore) if isinstance(restore, dict) else {}
                website_restore = restore.get("published_apps", {}) if isinstance(restore, dict) else {}
                restored_all = True
                for site in PublishedApp.query.filter_by(owner_id=user.id).all():
                    site.published = bool(website_restore.get(str(site.id), False))
                for bot in CreatedBot.query.filter_by(owner_id=user.id, deleted=False).all():
                    should_run = bool(bot_restore.get(str(bot.id), False))
                    if should_run:
                        try:
                            started = configure_created_bot_webhook(bot, decrypt_token(bot.encrypted_token))
                        except Exception:
                            started = False
                        if not started:
                            bot.active = False
                            restored_all = False
                    else:
                        bot.active = False
                db.session.commit()
                await update.message.reply_text("User unbanned." if restored_all else "User unbanned, but some bot runtimes need webhook configuration.")
                try:
                    notice = "Your account has been unbanned. All features of BOT WORLD have been activated again." if restored_all else "Your account has been unbanned. BOT WORLD access is restored, but some bot runtimes are waiting for configuration."
                    await context.bot.send_message(user.telegram_id, notice)
                except TelegramError:
                    pass
                return
            if action in ("start_bot", "stop_bot"):
                bot = CreatedBot.query.filter(
                    db.or_(
                        CreatedBot.username.ilike(value.lstrip("@")),
                        CreatedBot.bot_id.cast(db.String) == value,
                    )
                ).filter_by(deleted=False).first()
                if not bot:
                    await update.message.reply_text("Bot Not Found.")
                    return
                if action == "start_bot":
                    bot_owner = db.session.get(User, bot.owner_id)
                    if bot_owner and not bot_owner.is_premium and not bot.active:
                        active_count = CreatedBot.query.filter_by(owner_id=bot_owner.id, active=True, deleted=False).count()
                        if active_count >= 6:
                            await update.message.reply_text("The Free plan allows six active bots. The owner must upgrade to Premium before starting another bot.")
                            return
                    try:
                        runtime_active = configure_created_bot_webhook(bot, decrypt_token(bot.encrypted_token))
                    except Exception:
                        runtime_active = False
                    if not runtime_active:
                        bot.active = False
                        db.session.commit()
                        await update.message.reply_text("The bot could not be started. Check WEBHOOK_BASE_URL and the bot's webhook configuration.")
                        return
                else:
                    try:
                        telegram_request("deleteWebhook", token=decrypt_token(bot.encrypted_token), payload={"drop_pending_updates": False})
                    except Exception:
                        pass
                    bot.active = False
                    db.session.commit()
                await update.message.reply_text(f"@{bot.username} is now {'started' if bot.active else 'stopped'}.")
                return
        return

    if not context.user_data.get("awaiting_bot_token"):
        return
    if update.effective_chat.type != "private":
        await update.message.reply_text("For security, connect bot tokens only in this private chat.")
        return

    token = (update.message.text or "").strip()
    if len(token) > 200 or ":" not in token:
        await update.message.reply_text("That does not look like a valid BotFather token. Send the token again or /cancel.")
        return

    context.user_data["awaiting_bot_token"] = False
    try:
        details = telegram_request("getMe", token=token)
        bot_id = int(details["id"])
        with app.app_context():
            user = get_or_create_user(update.effective_user)
            existing = CreatedBot.query.filter_by(bot_id=bot_id).first()
            if existing:
                await update.message.reply_text("This bot is already connected to a BOT WORLD account. If you believe this is an error, contact support.")
                return
            active_count = CreatedBot.query.filter_by(owner_id=user.id, deleted=False, active=True).count()
            if not is_premium(user) and active_count >= 6:
                await update.message.reply_text("Your Free plan allows up to 6 active bots. Contact @Elior_plus for Premium information.")
                return
            created = CreatedBot(
                bot_id=bot_id,
                name=details.get("first_name", "Telegram Bot"),
                username=details["username"],
                encrypted_token=encrypt_token(token),
                owner_id=user.id,
                active=False,
                deleted=False,
            )
            db.session.add(created)
            db.session.flush()
            db.session.add(BotConfiguration(bot_id=created.id, settings={}))
            db.session.commit()
            try:
                runtime_active = configure_created_bot_webhook(created, token)
            except Exception:
                runtime_active = False
        status_text = "Active" if runtime_active else "Token validated and stored; runtime is waiting for WEBHOOK_BASE_URL."
        await update.message.reply_text(
            "✅ Bot Connected Successfully!\n\n"
            f"Bot Name: {details.get('first_name', 'Telegram Bot')}\n"
            f"Bot Username: @{details['username']}\n"
            f"Connection Time: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}\n"
            f"Status: {status_text}\n\n"
            "Your token has been stored securely."
        )
    except Exception:
        logging.warning("Bot token connection failed for Telegram user %s; sensitive details suppressed.", update.effective_user.id)
        await update.message.reply_text("I couldn't validate or connect that token. Please check it and try again. The token was not saved.")


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["awaiting_bot_token"] = False
    context.user_data.pop("owner_action", None)
    context.user_data.pop("broadcast_audience", None)
    context.user_data.pop("appeal_index", None)
    context.user_data.pop("support_message_id", None)
    if platform_owner(update.effective_user.id):
        await update.message.reply_text("Current action cancelled.", reply_markup=owner_menu())
    else:
        await update.message.reply_text("You are back at the main menu.", reply_markup=main_menu())


def run():
    if not TOKEN:
        raise RuntimeError("BOT_TOKEN is missing.")
    application = ApplicationBuilder().token(TOKEN).build()
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("admin", admin))
    application.add_handler(CommandHandler("cancel", cancel))
    application.add_handler(CallbackQueryHandler(menu_callback))
    application.add_handler(MessageHandler(filters.PHOTO | filters.VIDEO | filters.Document.ALL | filters.AUDIO | filters.VOICE, receive_broadcast_media))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, receive_bot_token))
    application.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=False)


if __name__ == "__main__":
    run()
