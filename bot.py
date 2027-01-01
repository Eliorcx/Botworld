import asyncio
import logging
import os
import re
from datetime import timedelta, timezone
from telegram import (
    InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup,
    ReplyKeyboardRemove, Update,
)
from telegram.ext import (
    Application, CallbackQueryHandler, CommandHandler, ContextTypes,
    MessageHandler, filters,
)
from app import (
    app as flask_app, db, User, CreatedBot, BotConfiguration,
    generate_special_id, encrypt_token, telegram_request, utcnow,
)

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("botworld.creator")
TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID = os.getenv("OWNER_TELEGRAM_ID", "").strip()
CHANNELS = [
    ("Developer Updates", "@Elior_updates", "https://t.me/Elior_updates"),
    ("BOT WORLD Official Channel", "@botworld_official", "https://t.me/botworld_official"),
]

MAIN_MENU = [
    ["👤 My Account", "🤖 Create Bot"],
    ["📂 My Bots", "⭐ Premium"],
    ["📊 Statistics", "💬 Support"],
    ["📢 Promotion"],
]
ADMIN_MENU = [
    ["🔎 Search User", "✉️ Message User"],
    ["💎 Activate Premium", "📋 Premium Users"],
    ["➖ Disable Premium", "🚫 Ban User"],
    ["♻️ Unban User", "📢 Broadcast"],
    ["🤖 Bot Control", "⬅️ Main Menu"],
]
CANCEL_WORDS = {"cancel", "❌ cancel", "⬅️ main menu", "main menu"}

def main_kb():
    return ReplyKeyboardMarkup(MAIN_MENU, resize_keyboard=True, is_persistent=True)

def admin_kb():
    return ReplyKeyboardMarkup(ADMIN_MENU, resize_keyboard=True, is_persistent=True)

def is_owner(uid):
    return bool(OWNER_ID) and str(uid) == OWNER_ID

def clear_flow(context):
    for key in ("state", "target_user_id", "message_user_target_id",
                "message_user_target_name", "pending_admin_message",
                "broadcast_audience"):
        context.user_data.pop(key, None)

def get_user(tg_user):
    user = User.query.filter_by(telegram_id=int(tg_user.id)).first()
    if not user:
        user = User(
            telegram_id=int(tg_user.id), special_id=generate_special_id(),
            username=tg_user.username, first_name=tg_user.first_name or "User",
        )
        db.session.add(user)
        db.session.commit()
        return user, True
    user.username = tg_user.username
    user.first_name = tg_user.first_name or user.first_name
    db.session.commit()
    return user, False

async def membership_ok(bot, uid):
    for _, channel, _ in CHANNELS:
        try:
            member = await bot.get_chat_member(chat_id=channel, user_id=uid)
            if member.status not in ("member", "administrator", "creator"):
                return False
        except Exception as exc:
            log.warning("Could not verify membership in %s: %s", channel, exc)
            return False
    return True

async def join_prompt(target):
    rows = [[InlineKeyboardButton("Join " + name, url=url)] for name, _, url in CHANNELS]
    rows.append([InlineKeyboardButton("✅ I've Joined", callback_data="join:verify")])
    message = "👋 Welcome to BOT WORLD!\n\nPlease join both required channels, then press I've Joined."
    if hasattr(target, "edit_message_text"):
        await target.edit_message_text(message, reply_markup=InlineKeyboardMarkup(rows))
    else:
        await target.reply_text(message, reply_markup=InlineKeyboardMarkup(rows))

async def main_menu(target):
    await target.reply_text(
        "🌍 WELCOME TO BOT WORLD!\n\nCreate and manage your own Telegram bots from one place.\n\nSelect an option below.",
        reply_markup=main_kb(),
    )

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    clear_flow(context)
    if not update.effective_user:
        return
    with flask_app.app_context():
        user, created = get_user(update.effective_user)
        if user.banned:
            await update.effective_message.reply_text("Your account has been banned. All features have been stopped.")
            return
    if created:
        await update.effective_message.reply_text(
            "Welcome to BOT WORLD! Your account has been registered.\n\nPlease send /start again to continue.",
            reply_markup=ReplyKeyboardRemove(),
        )
        return
    if not await membership_ok(context.bot, update.effective_user.id):
        await join_prompt(update.effective_message)
        return
    await main_menu(update.effective_message)

async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    clear_flow(context)
    if not update.effective_user or not is_owner(update.effective_user.id):
        await update.effective_message.reply_text("You are not authorized to use this command.")
        return
    await update.effective_message.reply_text(
        "👑 BOT WORLD ADMIN PANEL\n\nChoose an action. All admin controls are available below.",
        reply_markup=admin_kb(),
    )

async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if q.data != "join:verify":
        return
    clear_flow(context)
    uid = q.from_user.id
    with flask_app.app_context():
        user = User.query.filter_by(telegram_id=uid).first()
        if not user or user.banned:
            await q.edit_message_text("Your account is unavailable.")
            return
    if await membership_ok(context.bot, uid):
        await q.edit_message_text("Membership verified. Send /start to open BOT WORLD.")
    else:
        await q.answer("Kindly join all channels first.", show_alert=True)

def find_user(term):
    value = term.strip()
    username = value.lstrip("@")
    return User.query.filter(
        (User.special_id == value.upper()) |
        (User.telegram_id.cast(db.String) == username) |
        (db.func.lower(User.username) == username.lower())
    ).first()

async def show_user(update, target):
    total = CreatedBot.query.filter_by(owner_id=target.id).count()
    active = CreatedBot.query.filter_by(owner_id=target.id, deleted=False, active=True).count()
    expiry = target.premium_until
    if expiry and expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    expiry_text = expiry.strftime("%d %B %Y, %H:%M UTC") if expiry else "No active expiry"
    await update.effective_message.reply_text(
        f"👤 USER DETAILS\n\nName: {target.first_name or 'Unknown'}\n"
        f"Username: @{target.username}" if target.username else
        f"👤 USER DETAILS\n\nName: {target.first_name or 'Unknown'}\nUsername: Not set"
    )
    await update.effective_message.reply_text(
        f"Special User ID: {target.special_id}\nTelegram ID: {target.telegram_id}\n"
        f"Total Bots: {total}\nActive Bots: {active}\n"
        f"Plan: {'Premium' if target.is_premium else 'Free'}\n"
        f"Premium Expiry: {expiry_text}\nStatus: {'Banned' if target.banned else 'Active'}"
    )

async def begin_action(update, context, action):
    clear_flow(context)
    if action == "🔎 Search User":
        context.user_data["state"] = "search_user"
        prompt = "Send the username, Telegram ID, or Special User ID to search."
    elif action == "✉️ Message User":
        context.user_data["state"] = "message_user_target"
        prompt = "Send the recipient's username, Telegram ID, or Special User ID."
    elif action == "💎 Activate Premium":
        context.user_data["state"] = "premium_user"
        prompt = "Send the user's Special User ID."
    elif action == "➖ Disable Premium":
        context.user_data["state"] = "disable_premium"
        prompt = "Send the user's Special User ID to disable Premium."
    elif action == "🚫 Ban User":
        context.user_data["state"] = "ban_user"
        prompt = "Send the user's Special User ID to ban."
    elif action == "♻️ Unban User":
        context.user_data["state"] = "unban_user"
        prompt = "Send the user's Special User ID to unban."
    elif action == "📢 Broadcast":
        context.user_data["state"] = "broadcast_message"
        prompt = "Send the broadcast message. It will go to all non-banned BOT WORLD users."
    elif action == "🤖 Bot Control":
        context.user_data["state"] = "control_bot"
        prompt = "Send the username of the connected bot you want to control."
    else:
        return
    await update.effective_message.reply_text(prompt, reply_markup=admin_kb())

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not update.effective_message:
        return
    text = (update.effective_message.text or "").strip()
    uid = update.effective_user.id
    if not text:
        return

    # A menu selection always terminates the previous flow before starting another.
    if is_owner(uid) and text in ADMIN_MENU[0] + ADMIN_MENU[1] + ADMIN_MENU[2] + ADMIN_MENU[3] + ADMIN_MENU[4]:
        clear_flow(context)
        if text == "⬅️ Main Menu":
            await update.effective_message.reply_text("BOT WORLD main menu.", reply_markup=main_kb())
            return
        if text == "📋 Premium Users":
            with flask_app.app_context():
                users = User.query.all()
                premium_users = []
                for user in users:
                    if user.is_premium:
                        expiry = user.premium_until
                        if expiry and expiry.tzinfo is None:
                            expiry = expiry.replace(tzinfo=timezone.utc)
                        expiry_text = expiry.strftime("%d %b %Y, %H:%M UTC") if expiry else "Unknown"
                        premium_users.append(f"• {user.first_name or 'Unknown'}"
                                             f"{' (@' + user.username + ')' if user.username else ''}\n"
                                             f"  ID: {user.special_id}\n  Expires: {expiry_text}")
            pages = ["💎 ACTIVE PREMIUM USERS\n\n" + "\n\n".join(premium_users[i:i+25])
                     for i in range(0, len(premium_users), 25)]
            if not pages:
                pages = ["💎 There are currently no active Premium users."]
            for page in pages:
                await update.effective_message.reply_text(page, reply_markup=admin_kb())
            return
        await begin_action(update, context, text)
        return

    state = context.user_data.get("state")
    if not state:
        # Main menu buttons are handled here too, so no inline main menu is used.
        if text in sum(MAIN_MENU, []):
            clear_flow(context)
            if text == "👤 My Account":
                with flask_app.app_context():
                    user = User.query.filter_by(telegram_id=uid).first()
                    if not user:
                        return
                    expiry = user.premium_until
                    if expiry and expiry.tzinfo is None:
                        expiry = expiry.replace(tzinfo=timezone.utc)
                    await update.effective_message.reply_text(
                        f"👤 MY ACCOUNT\n\nSpecial User ID: {user.special_id}\n"
                        f"Telegram ID: {user.telegram_id}\nPlan: {'Premium' if user.is_premium else 'Free'}\n"
                        f"Premium Expiry: {expiry.strftime('%d %B %Y, %H:%M UTC') if expiry else 'Not applicable'}",
                        reply_markup=main_kb())
            elif text == "🤖 Create Bot":
                context.user_data["state"] = "connect_token"
                await update.effective_message.reply_text(
                    "Open @BotFather, create a bot, then send its API token here.", reply_markup=main_kb())
            elif text == "📂 My Bots":
                with flask_app.app_context():
                    user = User.query.filter_by(telegram_id=uid).first()
                    bots = CreatedBot.query.filter_by(owner_id=user.id, deleted=False).all() if user else []
                    listing = "\n\n".join(f"🤖 {b.name}\n@{b.username}\nStatus: {'Active' if b.active else 'Stopped'}" for b in bots)
                await update.effective_message.reply_text(listing or "You haven't connected any bots yet.", reply_markup=main_kb())
            elif text == "⭐ Premium":
                await update.effective_message.reply_text(
                    "⭐ BOT WORLD PREMIUM\n\n• Unlimited bot creation\n• No BOT WORLD watermark\n"
                    "• Customizable statistics\n• No channel restrictions\n\nContact @Elior_plus.",
                    reply_markup=main_kb())
            elif text == "📊 Statistics":
                with flask_app.app_context():
                    await update.effective_message.reply_text(
                        f"📊 BOT WORLD STATISTICS\n\nUsers: {User.query.count()}\n"
                        f"Bots created: {CreatedBot.query.count()}",
                        reply_markup=main_kb())
            elif text == "💬 Support":
                await update.effective_message.reply_text("💬 Contact BOT WORLD Support: @Elior_plus", reply_markup=main_kb())
            elif text == "📢 Promotion":
                await update.effective_message.reply_text("📢 Promotion: Coming Soon.", reply_markup=main_kb())
        return

    if text.lower() in CANCEL_WORDS:
        clear_flow(context)
        await update.effective_message.reply_text(
            "Session closed. Choose a new action.", reply_markup=admin_kb() if is_owner(uid) else main_kb())
        return

    if state == "connect_token":
        clear_flow(context)
        if len(text) > 200 or not re.fullmatch(r"\d{5,}:[A-Za-z0-9_-]{20,}", text):
            await update.effective_message.reply_text("That token format doesn't look valid. Open Create Bot and try again.", reply_markup=main_kb())
            return
        with flask_app.app_context():
            user = User.query.filter_by(telegram_id=uid).first()
            if not user or user.banned:
                return
            active = CreatedBot.query.filter_by(owner_id=user.id, deleted=False, active=True).count()
            if not user.is_premium and active >= 6:
                await update.effective_message.reply_text("You have reached the Free plan limit of 6 active bots.", reply_markup=main_kb())
                return
            try:
                info = await asyncio.to_thread(telegram_request, "getMe", text)
                if CreatedBot.query.filter_by(bot_id=int(info["id"])).first():
                    raise ValueError("This bot is already registered.")
                item = CreatedBot(bot_id=int(info["id"]), name=info.get("first_name", "Bot"),
                                  username=info["username"], encrypted_token=encrypt_token(text),
                                  owner_id=user.id, active=True)
                db.session.add(item)
                db.session.flush()
                db.session.add(BotConfiguration(bot_id=item.id, settings={}))
                db.session.commit()
            except Exception as exc:
                db.session.rollback()
                await update.effective_message.reply_text(f"Could not connect this bot: {str(exc)[:180]}", reply_markup=main_kb())
                return
        await update.effective_message.reply_text(
            f"✅ BOT CONNECTED\n\nName: {item.name}\nUsername: @{item.username}",
            reply_markup=main_kb())
        return

    if not is_owner(uid):
        clear_flow(context)
        return

    if state in ("search_user", "message_user_target", "premium_user", "disable_premium", "ban_user", "unban_user"):
        with flask_app.app_context():
            target = find_user(text) if state in ("search_user", "message_user_target") else User.query.filter_by(special_id=text.upper()).first()
            if not target:
                await update.effective_message.reply_text("User Not Found. Send another ID or choose a different admin action.", reply_markup=admin_kb())
                return
            if state == "search_user":
                clear_flow(context)
                await show_user(update, target)
                await update.effective_message.reply_text("Admin panel.", reply_markup=admin_kb())
                return
            if state == "message_user_target":
                context.user_data["message_user_target_id"] = target.telegram_id
                context.user_data["message_user_target_name"] = target.first_name or target.username or target.special_id
                context.user_data["state"] = "message_user_content"
                await update.effective_message.reply_text(
                    f"Recipient: {context.user_data['message_user_target_name']}\nNow send the exact message. It will be shown for confirmation before delivery.",
                    reply_markup=admin_kb())
                return
            if state == "premium_user":
                context.user_data["target_user_id"] = target.id
                context.user_data["state"] = "premium_duration"
                await update.effective_message.reply_text("Enter duration, e.g. 30 minutes, 2 hours, 7 days, 2 weeks, or 1 month.", reply_markup=admin_kb())
                return
            target_id = target.telegram_id
            if state == "disable_premium":
                target.premium_until = None
                result, notice = "Premium disabled. User returned to Free.", "Your BOT WORLD Premium membership has been disabled."
            elif state == "ban_user":
                target.banned = True
                for bot in CreatedBot.query.filter_by(owner_id=target.id, deleted=False).all():
                    bot.was_active_before_ban, bot.active = bool(bot.active), False
                result, notice = "User banned.", "Your BOT WORLD account has been banned."
            else:
                target.banned = False
                for bot in CreatedBot.query.filter_by(owner_id=target.id, deleted=False).all():
                    if bot.was_active_before_ban:
                        bot.active = True
                    bot.was_active_before_ban = False
                result, notice = "User unbanned.", "Your BOT WORLD account has been unbanned."
            db.session.commit()
        clear_flow(context)
        await update.effective_message.reply_text(result, reply_markup=admin_kb())
        try:
            await context.bot.send_message(target_id, notice)
        except Exception:
            pass
        return

    if state == "premium_duration":
        duration = parse_duration(text)
        if not duration:
            await update.effective_message.reply_text("Duration not recognized. Try 30 minutes, 2 hours, 7 days, 2 weeks, or 1 month.", reply_markup=admin_kb())
            return
        with flask_app.app_context():
            target = db.session.get(User, context.user_data.get("target_user_id"))
            if not target:
                clear_flow(context)
                await update.effective_message.reply_text("User Not Found.", reply_markup=admin_kb())
                return
            current = target.premium_until
            if current and current.tzinfo is None:
                current = current.replace(tzinfo=timezone.utc)
            target.premium_until = max(current, utcnow()) + duration if current else utcnow() + duration
            target_id = target.telegram_id
            expiry = target.premium_until.strftime("%d %B %Y, %H:%M UTC")
            db.session.commit()
        clear_flow(context)
        await update.effective_message.reply_text("✅ Premium activated.\nExpiry: " + expiry, reply_markup=admin_kb())
        try:
            await context.bot.send_message(target_id, "💎 Your BOT WORLD Premium membership has been activated.\nExpiry: " + expiry)
        except Exception:
            pass
        return

    if state == "message_user_content":
        context.user_data["pending_admin_message"] = text
        context.user_data["state"] = "message_user_confirm"
        target_name = context.user_data.get("message_user_target_name", "selected user")
        await update.effective_message.reply_text(
            f"✉️ MESSAGE PREVIEW\nTo: {target_name}\n\n{text}\n\nSend this message?",
            reply_markup=ReplyKeyboardMarkup([["✅ Send Message", "❌ Cancel"]], resize_keyboard=True))
        return

    if state == "message_user_confirm":
        if text != "✅ Send Message":
            clear_flow(context)
            await update.effective_message.reply_text("Message cancelled. Admin panel.", reply_markup=admin_kb())
            return
        target_id = context.user_data.get("message_user_target_id")
        message = context.user_data.get("pending_admin_message")
        clear_flow(context)
        try:
            await context.bot.send_message(chat_id=target_id, text=message)
            await update.effective_message.reply_text("✅ Message sent.", reply_markup=admin_kb())
        except Exception as exc:
            await update.effective_message.reply_text(f"Message could not be delivered: {str(exc)[:160]}", reply_markup=admin_kb())
        return

    if state == "broadcast_message":
        clear_flow(context)
        with flask_app.app_context():
            recipients = [u.telegram_id for u in User.query.filter_by(banned=False).all()]
        sent = failed = 0
        for recipient in recipients:
            try:
                await context.bot.send_message(recipient, text)
                sent += 1
            except Exception:
                failed += 1
            await asyncio.sleep(0.04)
        await update.effective_message.reply_text(f"Broadcast finished.\nSent: {sent}\nFailed: {failed}", reply_markup=admin_kb())
        return

    if state == "control_bot":
        clear_flow(context)
        with flask_app.app_context():
            item = CreatedBot.query.filter(
                db.func.lower(CreatedBot.username) == text.lstrip("@").lower(),
                CreatedBot.deleted.is_(False)
            ).first()
            if not item:
                await update.effective_message.reply_text("Bot Not Found.", reply_markup=admin_kb())
                return
            item.active = not item.active
            db.session.commit()
            status = "started" if item.active else "stopped"
        await update.effective_message.reply_text(f"@{item.username} saved status set to {status}.", reply_markup=admin_kb())

def parse_duration(value):
    match = re.fullmatch(r"\s*(\d+)\s*(minutes?|mins?|m|hours?|hrs?|h|days?|d|weeks?|w|months?)\s*", value.lower())
    if not match:
        return None
    amount, unit = int(match.group(1)), match.group(2)
    if amount < 1 or amount > 36500:
        return None
    if unit in ("m", "min", "mins", "minute", "minutes"):
        return timedelta(minutes=amount)
    if unit in ("h", "hr", "hrs", "hour", "hours"):
        return timedelta(hours=amount)
    if unit in ("d", "day", "days"):
        return timedelta(days=amount)
    if unit in ("w", "week", "weeks"):
        return timedelta(weeks=amount)
    if unit in ("month", "months"):
        return timedelta(days=30 * amount)
    return None

def main():
    if not TOKEN:
        raise RuntimeError("BOT_TOKEN is required to run the BOT WORLD Creator Bot.")
    application = Application.builder().token(TOKEN).build()
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("admin", admin_command))
    application.add_handler(CallbackQueryHandler(callback_handler))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    log.info("Starting BOT WORLD Creator Bot polling.")
    application.run_polling(drop_pending_updates=False, allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()
