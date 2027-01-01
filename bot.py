import asyncio
import logging
import os
import re
from datetime import timedelta, timezone
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters
from app import app as flask_app, db, User, CreatedBot, BotConfiguration, generate_special_id, encrypt_token, telegram_request, utcnow

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("botworld.creator")
TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID = os.getenv("OWNER_TELEGRAM_ID", "").strip()
CHANNELS = [
    ("Developer Updates", "@Elior_updates", "https://t.me/Elior_updates"),
    ("BOT WORLD Official Channel", "@botworld_official", "https://t.me/botworld_official"),
]
MAIN_MENU = [
    [("👤 My Account", "menu:account"), ("🤖 Create Bot", "menu:create")],
    [("📂 My Bots", "menu:bots"), ("⭐ Premium", "menu:premium")],
    [("📊 Statistics", "menu:stats"), ("💬 Support", "menu:support")],
    [("📢 Promotion", "menu:promotion")],
]
OWNER_MENU = [
    [("💎 Premium Management", "owner:premium"), ("🚫 User Management", "owner:users")],
    [("🔎 Search Users", "owner:search"), ("📢 Broadcast", "owner:broadcast")],
    [("🤖 Bot Control", "owner:control")],
]

def kb(rows):
    return InlineKeyboardMarkup([[InlineKeyboardButton(a, callback_data=b) for a, b in row] for row in rows])

def main_kb():
    return kb(MAIN_MENU)

def owner_kb():
    return kb(OWNER_MENU)

def back_kb(owner=False):
    return kb([[("⬅️ Back", "back:owner" if owner else "back:main")]])

def is_owner(uid):
    return bool(OWNER_ID) and str(uid) == OWNER_ID

def get_user(tg_user):
    user = User.query.filter_by(telegram_id=int(tg_user.id)).first()
    if not user:
        user = User(telegram_id=int(tg_user.id), special_id=generate_special_id(),
                    username=tg_user.username, first_name=tg_user.first_name or "User")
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
    message = "🌍 WELCOME TO BOT WORLD!\n\nCreate and manage your own Telegram bots from one place.\n\nSelect an option below to continue."
    if hasattr(target, "edit_message_text"):
        await target.edit_message_text(message, reply_markup=main_kb())
    else:
        await target.reply_text(message, reply_markup=main_kb())

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user:
        return
    with flask_app.app_context():
        user, created = get_user(update.effective_user)
        if user.banned:
            await update.effective_message.reply_text("Your account has been banned. All features have been stopped.")
            return
    if created:
        await update.effective_message.reply_text("Welcome to BOT WORLD! Your account has been registered.\n\nPlease send /start again to continue.")
        return
    if not await membership_ok(context.bot, update.effective_user.id):
        await join_prompt(update.effective_message)
        return
    await main_menu(update.effective_message)

async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not is_owner(update.effective_user.id):
        await update.effective_message.reply_text("You are not authorized to use this command.")
        return
    await update.effective_message.reply_text("👑 BOT WORLD OWNER PANEL\n\nChoose an administration section.", reply_markup=owner_kb())

async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    data, uid = q.data or "", q.from_user.id
    if data == "join:verify":
        with flask_app.app_context():
            user = User.query.filter_by(telegram_id=uid).first()
            if not user or user.banned:
                await q.edit_message_text("Your account is unavailable.")
                return
        if await membership_ok(context.bot, uid):
            await main_menu(q)
        else:
            await q.answer("Kindly join all channels first.", show_alert=True)
        return
    if data.startswith("owner:") or data.startswith("admin:"):
        if not is_owner(uid):
            await q.answer("Owner only.", show_alert=True)
            return
        await owner_callback(q, context, data)
        return
    if data.startswith("back:"):
        if data.endswith("owner") and is_owner(uid):
            await q.edit_message_text("👑 BOT WORLD OWNER PANEL", reply_markup=owner_kb())
        else:
            await main_menu(q)
        return

    with flask_app.app_context():
        user = User.query.filter_by(telegram_id=uid).first()
        if not user or user.banned:
            await q.edit_message_text("Your account is unavailable.")
            return
        if not await membership_ok(context.bot, uid):
            await join_prompt(q)
            return

        if data == "menu:account":
            active = CreatedBot.query.filter_by(owner_id=user.id, deleted=False, active=True).count()
            deleted = CreatedBot.query.filter_by(owner_id=user.id, deleted=True).count()
            expiry = user.premium_until
            if expiry and expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
            expiry_text = expiry.strftime("%d %B %Y, %H:%M UTC") if expiry else "Not applicable"
            await q.edit_message_text(
                "👤 MY ACCOUNT\n\n"
                f"Special User ID: {user.special_id}\nTelegram ID: {user.telegram_id}\n"
                f"Active Bots: {active}\nDeleted Bots: {deleted}\n"
                f"Account Plan: {'Premium' if user.is_premium else 'Free'}\nPremium Expiry: {expiry_text}",
                reply_markup=back_kb(),
            )
        elif data == "menu:create":
            active = CreatedBot.query.filter_by(owner_id=user.id, deleted=False, active=True).count()
            if not user.is_premium and active >= 6:
                await q.edit_message_text("You have reached the Free plan limit of 6 active bots. Upgrade to Premium for unlimited bot creation.", reply_markup=back_kb())
                return
            rows = [
                [InlineKeyboardButton("🤖 Open BotFather", url="https://t.me/BotFather")],
                [InlineKeyboardButton("🔑 Connect Your Bot Token", callback_data="create:token")],
                [InlineKeyboardButton("⬅️ Back", callback_data="back:main")],
            ]
            await q.edit_message_text(
                "🤖 CREATE BOT\n\n1. Open BotFather and create your Telegram bot.\n"
                "2. Copy its API token.\n3. Return here and choose Connect Your Bot Token.",
                reply_markup=InlineKeyboardMarkup(rows),
            )
        elif data == "create:token":
            context.user_data["state"] = "connect_token"
            await q.edit_message_text("Send your BotFather API token in your next message. Your token will be validated and stored encrypted.")
        elif data == "menu:bots":
            bots = CreatedBot.query.filter_by(owner_id=user.id, deleted=False).order_by(CreatedBot.created_at.desc()).all()
            if not bots:
                await q.edit_message_text("📂 You haven't connected any bots yet.", reply_markup=back_kb())
                return
            lines, rows = ["📂 MY BOTS\n"], []
            for item in bots:
                lines.append(f"🤖 {item.name}\n@{item.username}\nStatus: {'Active' if item.active else 'Stopped'}\n")
                rows.append([InlineKeyboardButton("🗑 Delete @" + item.username, callback_data=f"delete:{item.id}")])
            rows.append([InlineKeyboardButton("⬅️ Back", callback_data="back:main")])
            await q.edit_message_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(rows))
        elif data.startswith("delete:"):
            bot_id = int(data.split(":", 1)[1])
            item = CreatedBot.query.filter_by(id=bot_id, owner_id=user.id, deleted=False).first()
            if not item:
                await q.answer("Bot not found.", show_alert=True)
                return
            item.deleted, item.active = True, False
            db.session.commit()
            await q.edit_message_text("✅ @" + item.username + " has been deleted from your active bot list.", reply_markup=back_kb())
        elif data == "menu:premium":
            rows = [
                [InlineKeyboardButton("💎 Get Premium Now", url="https://t.me/Elior_plus")],
                [InlineKeyboardButton("⬅️ Back", callback_data="back:main")],
            ]
            await q.edit_message_text(
                "⭐ BOT WORLD PREMIUM\n\n• Unlimited bot creation\n• No BOT WORLD watermark\n"
                "• Customizable statistics\n• No channel restrictions\n• Additional Premium features",
                reply_markup=InlineKeyboardMarkup(rows),
            )
        elif data == "menu:stats":
            users = User.query.count()
            created = CreatedBot.query.count()
            deleted = CreatedBot.query.filter_by(deleted=True).count()
            premium = sum(1 for u in User.query.all() if u.is_premium)
            await q.edit_message_text(
                "📊 BOT WORLD STATISTICS\n\n"
                f"Statistics Ratio (Bots:Users): {created}:{users}\n"
                f"Total Users: {users}\nTotal Bots Created: {created}\n"
                f"Total Bots Deleted: {deleted}\nTotal Premium Users: {premium}\n\nCreated by Elior",
                reply_markup=back_kb(),
            )
        elif data == "menu:promotion":
            await q.edit_message_text("📢 PROMOTION\n\nComing Soon...", reply_markup=back_kb())
        elif data == "menu:support":
            await q.edit_message_text("💬 Support is not configured yet.", reply_markup=back_kb())

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not update.effective_message:
        return
    state = context.user_data.get("state")
    if not state:
        return
    text = (update.effective_message.text or "").strip()
    uid = update.effective_user.id

    if state == "connect_token":
        context.user_data.pop("state", None)
        if len(text) > 200 or not re.fullmatch(r"\d{5,}:[A-Za-z0-9_-]{20,}", text):
            await update.effective_message.reply_text("That token format doesn't look valid. Open Create Bot and try again.")
            return
        with flask_app.app_context():
            user = User.query.filter_by(telegram_id=uid).first()
            if not user or user.banned:
                return
            active = CreatedBot.query.filter_by(owner_id=user.id, deleted=False, active=True).count()
            if not user.is_premium and active >= 6:
                await update.effective_message.reply_text("You have reached the Free plan limit of 6 active bots.")
                return
            try:
                info = await asyncio.to_thread(telegram_request, "getMe", text)
            except Exception:
                await update.effective_message.reply_text("Telegram could not validate this bot token. Please check it and try again.")
                return
            if CreatedBot.query.filter_by(bot_id=int(info["id"])).first():
                await update.effective_message.reply_text("This bot is already registered.")
                return
            item = CreatedBot(
                bot_id=int(info["id"]), name=info.get("first_name", "Bot"),
                username=info["username"], encrypted_token=encrypt_token(text),
                owner_id=user.id, active=True,
            )
            db.session.add(item)
            db.session.flush()
            db.session.add(BotConfiguration(bot_id=item.id, settings={}))
            db.session.commit()
            stamp = item.created_at
            if stamp and stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            stamp_text = stamp.strftime("%d %B %Y, %H:%M UTC") if stamp else "Just now"
            await update.effective_message.reply_text(
                "✅ BOT SUCCESSFULLY CONNECTED!\n\nYour bot has been successfully connected to BOT WORLD.\n\n"
                f"Bot Name: {item.name}\nBot Username: @{item.username}\n"
                f"Connection Status: Connected\nConnection Time: {stamp_text}\n\n"
                "You can find this bot in 📂 My Bots.\n"
                "Its individual bot features will be configured in a later development stage.",
                reply_markup=main_kb(),
            )
        return

    if not is_owner(uid):
        context.user_data.pop("state", None)
        return

    if state == "premium_user":
        with flask_app.app_context():
            target = User.query.filter_by(special_id=text.upper()).first()
            if not target:
                await update.effective_message.reply_text("User Not Found.")
                return
            context.user_data["target_user_id"] = target.id
            context.user_data["state"] = "premium_duration"
            await update.effective_message.reply_text("Enter duration, e.g. 30 minutes, 2 hours, 7 days, 2 weeks, or 1 month.")
        return
    if state == "premium_duration":
        duration = parse_duration(text)
        if not duration:
            await update.effective_message.reply_text("Duration not recognized. Try 30 minutes, 2 hours, 7 days, 2 weeks, or 1 month.")
            return
        with flask_app.app_context():
            target = db.session.get(User, context.user_data.get("target_user_id"))
            if not target:
                context.user_data.pop("state", None)
                await update.effective_message.reply_text("User Not Found.")
                return
            current = target.premium_until
            if current and current.tzinfo is None:
                current = current.replace(tzinfo=timezone.utc)
            target.premium_until = max(current, utcnow()) + duration if current else utcnow() + duration
            target_id = target.telegram_id
            expiry = target.premium_until.strftime("%d %B %Y, %H:%M UTC")
            db.session.commit()
        context.user_data.pop("state", None)
        context.user_data.pop("target_user_id", None)
        await update.effective_message.reply_text("✅ Premium activated.\nExpiry: " + expiry)
        try:
            await context.bot.send_message(target_id, "💎 Your BOT WORLD Premium membership has been activated.\nExpiry: " + expiry)
        except Exception:
            pass
        return
    if state in ("disable_premium", "ban_user", "unban_user"):
        with flask_app.app_context():
            target = User.query.filter_by(special_id=text.upper()).first()
            if not target:
                await update.effective_message.reply_text("User Not Found.")
                return
            target_id = target.telegram_id
            if state == "disable_premium":
                target.premium_until = None
                result, notice = "Premium disabled. The user's account has returned to Free.", "Your BOT WORLD Premium membership has been disabled. Your account is now Free."
            elif state == "ban_user":
                if not target.banned:
                    target.banned = True
                    for item in CreatedBot.query.filter_by(owner_id=target.id, deleted=False).all():
                        item.was_active_before_ban, item.active = bool(item.active), False
                result, notice = "User banned.", "Your account has been banned. All features have been stopped."
            else:
                target.banned = False
                for item in CreatedBot.query.filter_by(owner_id=target.id, deleted=False).all():
                    if item.was_active_before_ban:
                        item.active = True
                    item.was_active_before_ban = False
                result, notice = "User unbanned.", "Your account has been unbanned. All features of BOT WORLD have been activated again."
            db.session.commit()
        context.user_data.pop("state", None)
        await update.effective_message.reply_text(result)
        try:
            await context.bot.send_message(target_id, notice)
        except Exception:
            pass
        return
    if state == "search_user":
        with flask_app.app_context():
            term = text.lstrip("@")
            target = User.query.filter(
                (User.special_id == text.upper()) |
                (User.telegram_id.cast(db.String) == term) |
                (db.func.lower(User.username) == term.lower())
            ).first()
            if not target:
                await update.effective_message.reply_text("User Not Found.")
                return
            total = CreatedBot.query.filter_by(owner_id=target.id).count()
            active = CreatedBot.query.filter_by(owner_id=target.id, deleted=False, active=True).count()
            plan = "Premium" if target.is_premium else "Free"
            await update.effective_message.reply_text(
                f"USER INFORMATION\n\nSpecial User ID: {target.special_id}\nTelegram ID: {target.telegram_id}\n"
                f"Total Bots Created: {total}\nActive Bots: {active}\nAccount Plan: {plan}\n"
                f"Account Status: {'Banned' if target.banned else 'Active'}"
            )
        context.user_data.pop("state", None)
        return
    if state == "broadcast_message":
        audience = context.user_data.pop("broadcast_audience", "users")
        context.user_data.pop("state", None)
        if audience in ("created", "both"):
            await update.effective_message.reply_text("Broadcasting to individual created-bot audiences is not available until that runtime is implemented.")
        if audience in ("users", "both"):
            with flask_app.app_context():
                recipients = [u.telegram_id for u in User.query.filter_by(banned=False).all() if not u.is_premium]
            sent = failed = 0
            for recipient in recipients:
                try:
                    await context.bot.send_message(recipient, text)
                    sent += 1
                except Exception:
                    failed += 1
                await asyncio.sleep(0.04)
            await update.effective_message.reply_text(f"Broadcast finished.\nSent: {sent}\nFailed: {failed}")
        return
    if state == "control_bot":
        context.user_data.pop("state", None)
        with flask_app.app_context():
            item = CreatedBot.query.filter(
                db.func.lower(CreatedBot.username) == text.lstrip("@").lower(),
                CreatedBot.deleted.is_(False)
            ).first()
            if not item:
                await update.effective_message.reply_text("Bot Not Found.")
                return
            rows = [[
                InlineKeyboardButton("▶️ Start Bot", callback_data=f"admin:start:{item.id}"),
                InlineKeyboardButton("⏹ Stop Bot", callback_data=f"admin:stop:{item.id}"),
            ], [InlineKeyboardButton("⬅️ Back", callback_data="back:owner")]]
            await update.effective_message.reply_text(
                f"Selected @{item.username}.\n\nThese buttons update its saved platform status. Actual runtime controls belong to the later individual-bot stage.",
                reply_markup=InlineKeyboardMarkup(rows),
            )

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

async def owner_callback(q, context, data):
    if data == "owner:premium":
        await q.edit_message_text("💎 PREMIUM MANAGEMENT", reply_markup=kb([
            [("Activate Premium", "admin:activate_premium")],
            [("Disable Premium", "admin:disable_premium")],
            [("⬅️ Back", "back:owner")],
        ]))
    elif data == "owner:users":
        await q.edit_message_text("🚫 USER MANAGEMENT", reply_markup=kb([
            [("Ban User", "admin:ban")], [("Unban User", "admin:unban")],
            [("⬅️ Back", "back:owner")],
        ]))
    elif data == "owner:search":
        context.user_data["state"] = "search_user"
        await q.edit_message_text("Send a username, Telegram ID, or Special User ID.")
    elif data == "owner:broadcast":
        await q.edit_message_text("📢 Choose the broadcast audience.", reply_markup=kb([
            [("BOT WORLD Users", "admin:broadcast:users")],
            [("Created Bots", "admin:broadcast:created")],
            [("Both", "admin:broadcast:both")],
            [("⬅️ Back", "back:owner")],
        ]))
    elif data == "owner:control":
        context.user_data["state"] = "control_bot"
        await q.edit_message_text("Send the username of the connected bot you want to control.")
    elif data == "admin:activate_premium":
        context.user_data["state"] = "premium_user"
        await q.edit_message_text("Send the user's Special User ID.")
    elif data == "admin:disable_premium":
        context.user_data["state"] = "disable_premium"
        await q.edit_message_text("Send the user's Special User ID.")
    elif data == "admin:ban":
        context.user_data["state"] = "ban_user"
        await q.edit_message_text("Send the user's Special User ID to ban.")
    elif data == "admin:unban":
        context.user_data["state"] = "unban_user"
        await q.edit_message_text("Send the user's Special User ID to unban.")
    elif data.startswith("admin:broadcast:"):
        context.user_data["broadcast_audience"] = data.rsplit(":", 1)[1]
        context.user_data["state"] = "broadcast_message"
        await q.edit_message_text("Send the broadcast text.")
    elif data.startswith("admin:start:") or data.startswith("admin:stop:"):
        action, bot_id = data.split(":")[1], int(data.split(":")[2])
        with flask_app.app_context():
            item = db.session.get(CreatedBot, bot_id)
            if not item or item.deleted:
                await q.edit_message_text("Bot Not Found.")
                return
            item.active = action == "start"
            db.session.commit()
            await q.edit_message_text(
                f"@{item.username} saved status set to {'started' if item.active else 'stopped'}.\n"
                "Actual runtime control will be implemented in the individual-bot development stage.",
                reply_markup=back_kb(owner=True),
            )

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
